"""单集多角色工作流。模型提交产物，宿主决定人审、制作和版本交接。"""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END
from langgraph.runtime import Runtime
from langgraph.types import StreamWriter

from chain_parallelism.api_services.video_routes import allowed_segment_seconds
from chain_parallelism.creative.artifacts import ArtifactError, content_digest
from chain_parallelism.creative.episode_layouts import layout_id_for_scene, layout_ids
from chain_parallelism.creative.episode_timing import round_seconds, rounded_schedule
from chain_parallelism.creative.image_prompt import scene_layout_version
from chain_parallelism.creative.media_outcome import failed_redraw, review_failure
from chain_parallelism.orchestration.review_contract import available_image_revisions
from chain_parallelism.video_concat.client import (
    EPISODE_DIRECTOR_LIMIT_SECONDS,
    EPISODE_MAX_DURATION_MS,
    MAX_CLIPS,
    legacy_delivery_limit_ms,
)

STAGES = ("story", "estimate", "layout", "director", "assets", "photography", "frames", "videos", "delivery")
REVIEW_STAGES = ("story", "layout", "director", "assets", "frames", "videos")
LABELS = dict(story="分场剧本", estimate="导演估时", layout="场景空间布局", director="导演分镜",
              assets="资产与变体", photography="摄影分组与成对提示词", frames="提示词与实际首帧",
              videos="分段视频", delivery="成片交付")
GOALS = {
    "story": "完成本集分场剧本和情绪曲线，交用户审阅。",
    "estimate": "仅估算拍完这一版剧本所需的表演时长，给出依据和毫秒数。",
    "layout": "按剧本的 layout_id 为每个重要地点各画一张平面设计图。画给搭景人员用于搭建空景：用建筑平面线图标出边界、出入口、固定设施及主要工作区，用简短英文标注。剧本中的操作只用于判断哪些空间关系需要保留。独立过场无需平面设计图。",
    "director": "逐场写分镜。重要地点依据该地点已确认的平面图，独立过场依据剧本。逐镜标明是否接续上一镜无切镜拍摄，估计表演时长并设计切点。",
    "assets": "保存角色、场景和道具实际使用的变体和生图提示词，选择需要制作的版本。",
    "photography": "默认每个独立镜头各排一段视频，无切镜的连续动作合算一镜。只有不足 5 秒的镜头可与同场相邻镜头合段。为每段保存配套首帧词与视频词、实际参考版本和镜头时间轴。",
}
MEDIA_PHASES = {"layout": "layout_images", "assets": "asset_images", "frames": "first_frames",
                "videos": "videos", "delivery": "delivery"}
ROW_KEYS = {"layout": "layout_images", "assets": "variant_images", "frames": "first_frames"}
AUTHOR_PHASE = {"frames": "photography", "videos": "photography", "delivery": "photography"}
ARTIFACTS = ("director_estimate", "layout_specs", "layout_images", "approved_layouts", "director_draft",
             "asset_variants", "selected_variant_ids", "variant_images", "prompt_pairs", "first_frames",
             "approved_frames", "frame_suggestions", "portrait_evidence", "portrait_evidence_versions")
INTENT_KEYS = ("story_spec", "story_emotion_curve", "director_estimate", "layout_specs", "approved_layouts",
               "director_draft", "director_storyboard", "asset_specs", "asset_variants", "selected_variant_ids",
               "video_groups", "prompt_pairs", "approved_frames", "dialog_regenerations")
STOP_PHASE = {**dict.fromkeys(("producer", "outline", "bible", "story"), "story"),
              **dict.fromkeys(("segment_plan", "storyboard"), "director"),
              "image_prompts": "assets", "media_worker": "assets", "plot": "frames",
              "video_worker": "videos", "video_concat": "delivery"}


def enabled(state):
    return state.get("request", {}).get("production", {}).get("review_workflow") == "episode_v2"


def _intent_inputs(artifacts):
    inputs = {key: artifacts.get(key) for key in INTENT_KEYS}
    if artifacts.get("portrait_evidence"):
        inputs["portrait_evidence"] = artifacts["portrait_evidence"]
    return inputs


def baseline(artifacts):
    return {key: content_digest(value) for key, value in _intent_inputs(artifacts).items()}


def effective_stop(state):
    phase = state["dialog"]["phase"]
    goal = STOP_PHASE[state["request"]["production"].get("stop_after", "producer")]
    if phase == "videos" and state["request"]["production"].get("stop_after") == "plot":
        return "plot"
    if STAGES.index(phase) > STAGES.index(goal):
        raise ArtifactError("本阶段超出本集请求的停止点。")
    return {"story": "producer", "estimate": "story", "layout": "media_worker",
            "director": "storyboard", "assets": "media_worker", "photography": "plot",
            "frames": "plot", "videos": "video_worker", "delivery": "video_concat"}[phase]


def approval_digest(state):
    """媒体许可绑定已审内容与本次输入。执行节点写回的产物不会改变输入许可。"""
    from chain_parallelism.production import ProductionOptions

    artifacts, dialog = state["artifacts"], state["dialog"]
    phase = dialog["phase"]
    production = ProductionOptions.model_validate(state["request"]["production"])
    inputs = _intent_inputs(artifacts)
    for key, start in (("layout_images", "director"), ("variant_images", "photography"), ("first_frames", "videos")):
        if STAGES.index(phase) >= STAGES.index(start):
            inputs[key] = artifacts.get(key)
    if phase == "delivery":
        inputs["videos"] = (artifacts.get("render_manifest") or {}).get("segments")
        if "delivery_max_duration_ms" in dialog:
            inputs["delivery_max_duration_ms"] = dialog["delivery_max_duration_ms"]
    return content_digest({"phase": phase, "inputs": inputs, "targets": dialog.get("targets"),
                           "selected": dialog.get("delivery_segments"), "edits": dialog.get("delivery_edits"),
                           "production": ProductionOptions.model_validate(production.model_dump()).model_dump(),
                           "uploads": state["request"].get("reference_images") or []})


def _scene_ids(artifacts):
    return [scene["scene_id"] for scene in artifacts["story_spec"]["scenes"]]


def _segment_ids(artifacts):
    return [g["segment_id"] for g in (artifacts.get("video_groups") or {}).get("groups", [])]


def record_pair_repairs(state, receipt):
    """保留仍需修订的段号，避免旧版提示词满足新一轮送审。"""
    dialog = state["dialog"]
    pending = set(dialog.get("pending_prompt_repairs", ()))
    # 修订中重放上一版的幂等回执，不代表用户新要求已成功写入。
    accepted = receipt.get("items", ()) if dialog.get("mode") == "revise" else receipt.get("versions", {})
    pending.difference_update(accepted)
    pending.update(row.get("segment_id") for row in receipt.get("failed", ()))
    targets = dialog.get("targets")
    unresolved = [sid for sid in _segment_ids(state["artifacts"])
                  if sid in pending and (not targets or sid in targets)]
    if unresolved:
        dialog["pending_prompt_repairs"] = unresolved
    else:
        dialog.pop("pending_prompt_repairs", None)


def validate_takes(shots, production):
    """A no-cut take must fit in one independent VP generation, including its first beat."""
    if not any("continues_previous_shot" in shot for shot in shots):
        return  # Previously approved scenes did not record editorial boundaries.
    limit = production.get("generated_segment_duration_seconds") or 15
    first = None
    elapsed = Decimal(0)
    for shot in shots:
        sid = shot["shot_id"]
        continuous = shot.get("continues_previous_shot")
        if type(continuous) is not bool:
            raise ArtifactError(f"{sid} 需要标明是否跟上一镜无切镜连续。")
        if continuous and first is None:
            raise ArtifactError(f"{sid} 是本场首镜，continues_previous_shot 应为 false。")
        if not continuous:
            first, elapsed = sid, Decimal(0)
        elapsed += Decimal(str(shot["estimated_seconds"]))
        if elapsed > limit:
            raise ArtifactError(f"{first} 至 {sid} 的无切镜表演共 {elapsed:g} 秒，超过单段 {limit} 秒。"
                                "请缩短表演，或在分镜中设计明确的切点并描述切入的机位或画面。")


def _validate_take_group(group, shots, options, *, changed_schedule, rounded):
    durations = {}
    first = None
    for shot_id in group["shot_ids"]:
        shot = shots[shot_id]
        if first is None or not shot.get("continues_previous_shot"):
            first = shot_id
            durations[first] = Decimal(0)
        durations[first] += Decimal(str(shot["estimated_seconds"]))
    long_takes = [shot_id for shot_id, duration in durations.items() if duration >= 5]
    if len(long_takes) > 1:
        raise ArtifactError(f"{group['segment_id']} 含多个达到 5 秒的独立镜头（{'、'.join(long_takes)}）。"
                            "请分别排为视频，只有不足 5 秒的独立镜头可以与同场相邻镜头合并。"
                            "如拆段会切断对白，请先调整导演分镜的切点或对白落点。")
    performance = sum(durations.values())
    seconds = group["request_seconds"]
    if performance > 15 or (performance > seconds and not rounded):
        raise ArtifactError(f"{group['segment_id']} 的表演共 {performance:g} 秒，超过所选的 {seconds} 秒档。")
    if not options.get("generated_segment_duration_seconds") and not options.get("total_duration_seconds"):
        ceiling = next(n for n in allowed_segment_seconds("veyra-pro-direct") if n >= performance)
        expected = max(5, round_seconds(performance)) if rounded else ceiling
        # Approved schedules can predate either change in booking policy.
        legacy_fit = not changed_schedule and seconds in (ceiling, next(n for n in (5, 10, 15) if n >= performance))
        if seconds != expected and not legacy_fit:
            rule = "合计后四舍五入" if rounded else "最短可容纳"
            raise ArtifactError(f"{group['segment_id']} 的表演共 {performance:g} 秒，请选{rule}的 {expected} 秒档。")


def validate_groups(state, *, max_clips=MAX_CLIPS, previous_schedule=None):
    """恰好到达导演时限时仍可开最后一段，之后不能再排段。"""
    artifacts = state["artifacts"]
    groups = (artifacts.get("video_groups") or {}).get("groups") or []
    if not groups or len(groups) > max_clips:
        raise ArtifactError(f"本集需包含 1 至 {max_clips} 个连续生成段。")
    board = artifacts.get("director_storyboard") or {}
    shots = {shot["shot_id"]: shot for scene in board.values() for shot in scene["shots"]}
    shot_scenes = {shot["shot_id"]: scene_id for scene_id, scene in board.items() for shot in scene["shots"]}
    # Old approved schedules can still render or receive isolated reference/prompt corrections.
    current_policy = "skill.take-segment-prompts" in (state.get("creative_references") or {})
    unchanged = {(tuple(g["shot_ids"]), g["request_seconds"]) for g in (previous_schedule or {}).get("groups", [])}
    cumulative = 0
    options = state["request"]["production"]
    limit = EPISODE_MAX_DURATION_MS // 1000
    for scene in board.values():
        validate_takes(scene["shots"], options)
    continuous = {shot["shot_id"] for scene in board.values() for shot in scene["shots"]
                  if shot.get("continues_previous_shot") is True}
    if continuous or (board and (current_policy or previous_schedule is not None)):
        scene_order = _scene_ids(artifacts) if artifacts.get("story_spec") else list(board)
        if set(scene_order) != set(board):
            raise ArtifactError("请先保存全部场次的导演分镜，再安排视频分组。")
        expected = [shot["shot_id"] for scene_id in scene_order for shot in board[scene_id]["shots"]]
        if [sid for group in groups for sid in group["shot_ids"]] != expected:
            raise ArtifactError("摄影分组必须按导演分镜原顺序完整覆盖每个镜头。")
    for index, group in enumerate(groups, 1):
        seconds = group["request_seconds"]
        if type(seconds) is not int or seconds not in allowed_segment_seconds("veyra-pro-direct"):
            raise ArtifactError("VP 直通的每个生成段必须为 5 至 15 的整数秒。")
        if group["segment_id"] != f"segment_{index}":
            raise ArtifactError("生成段须按 segment_1 到 segment_N 排列。")
        if shot_scenes:
            scenes = {shot_scenes.get(sid) for sid in group["shot_ids"]}
            if len(scenes) != 1 or None in scenes:
                raise ArtifactError(f"{group['segment_id']} 的镜头必须属于同一场。")
            if group["shot_ids"][0] in continuous:
                raise ArtifactError(f"{group['segment_id']} 从 {group['shot_ids'][0]} 开始会切断导演的无切镜表演。"
                                    "请把这组连续镜头放进同一条 VP 视频，或请导演修改切点。")
            current_board = current_policy and all("continues_previous_shot" in shots[sid] for sid in group["shot_ids"])
            changed_schedule = previous_schedule is not None and (tuple(group["shot_ids"]), seconds) not in unchanged
            if current_board or changed_schedule:
                if shots[group["shot_ids"][0]].get("continued_dialogue_ids"):
                    raise ArtifactError(f"{group['segment_id']} 的起点会切断对白。请将整句对白保留在同一视频段。")
                _validate_take_group(group, shots, options, changed_schedule=changed_schedule,
                                     rounded=rounded_schedule(state))
        if cumulative > EPISODE_DIRECTOR_LIMIT_SECONDS:
            raise ArtifactError(f"只有最后一段可越过 {EPISODE_DIRECTOR_LIMIT_SECONDS} 秒，整集最多 {limit} 秒。请重新合段。")
        if cumulative + seconds > limit:
            raise ArtifactError(f"当前任务的生成段合计超过 {limit} 秒。请重新合段。")
        if options.get("generated_segment_duration_seconds") not in (None, seconds):
            raise ArtifactError("分组与用户指定的固定段长不符。")
        cumulative += seconds
    target = options.get("total_duration_seconds")
    if target is not None and target != cumulative:
        raise ArtifactError("生成段总时长与用户指定的整集时长不符。")
    return cumulative


def manager_goal(state):
    phase = state["dialog"]["phase"]
    goal = GOALS.get(phase, "")
    if phase in {"estimate", "director"}:
        return goal + f" 导演估时及分镜表演时长上限为 {EPISODE_DIRECTOR_LIMIT_SECONDS} 秒。超时保留剧本，等待拆集。"
    if phase == "photography":
        goal += (f" 排至恰好 {EPISODE_DIRECTOR_LIMIT_SECONDS} 秒仍可开最后一段，仅最后一段可跨线，"
                 f"整集实测最多 {EPISODE_MAX_DURATION_MS // 1000} 秒。")
    return goal


def _duration_ms(artifacts):
    return sum(Decimal(str(shot["estimated_seconds"])) * 1000
               for row in artifacts["director_draft"].values() for shot in row["shots"])


def _require_ids(items, expected, label):
    if set(items or {}) != set(expected):
        raise ArtifactError(f"{label}必须完整覆盖本版全部对象。")


def _gallery_inputs(artifacts, gallery):
    """按条目比较可见产物的创作输入，单纯再保存一次增加版本号不算修订。"""
    groups = {g["segment_id"]: g for g in (artifacts.get("video_groups") or {}).get("groups", [])}
    versions = {}
    for item in gallery["items"]:
        key = item["id"]
        if gallery["kind"] == "assets":
            asset = (artifacts.get("asset_specs") or {}).get(key)
            variant = (artifacts.get("asset_variants") or {}).get(key)
            if not asset or not variant or not (variant["required"] or key in (artifacts.get("selected_variant_ids") or [])):
                continue
            inputs = [asset.get(k) for k in ("name", "description", "image_prompt", "reference_id")]
            inputs.append(variant.get("scene_id"))
            operation = variant.get("image_revision")
        else:
            pair = (artifacts.get("prompt_pairs") or {}).get(key)
            if key not in groups or not pair:
                continue
            inputs = [pair.get(k) for k in ("scene_id", "image_prompt", "reference_ids")]
            operation = pair.get("image_revision")
            if gallery["kind"] == "videos":
                inputs.extend([pair.get("video_prompt"), pair.get("video_references"),
                               groups[key]["request_seconds"], groups[key]["shot_ids"]])
        if operation:
            inputs.append(operation)
        versions[key] = content_digest(inputs)
    return versions


def _check_gallery_submission(state):
    dialog = state["dialog"]
    if not (gallery := dialog.get("gallery_revision")):
        return
    current = _gallery_inputs(state["artifacts"], gallery)
    queued = set(dialog.get("regeneration_requests") or [])
    kind = gallery["kind"]
    unfinished = []
    for item in gallery["items"]:
        key = item["id"]
        request = (dialog.get("image_revision_requests") or {}).get(key)
        if request:
            field = "asset_variants" if kind == "assets" else "prompt_pairs"
            row = (state["artifacts"].get(field) or {}).get(key) or {}
            operation = row.get("image_revision") or {}
            if (operation.get("mode") != request["mode"]
                    or (operation.get("base") or {}).get("revision") != request["base_revision"]):
                unfinished.append(key)
                continue
        redraw = f"{kind}:{key}" in queued or kind == "videos" and f"frames:{key}" in queued
        if key not in current or current[key] == gallery["before"].get(key) and not redraw:
            unfinished.append(key)
    if unfinished:
        raise ArtifactError("下列选中素材尚未按逐项意见修订或登记重抽：" + "、".join(unfinished))


def _validate_submission(state, *, max_clips):
    _check_gallery_submission(state)
    a = state["artifacts"]
    phase = state["dialog"]["phase"]
    story = a.get("story_spec") or {}
    if story.get("schema_version") != 3 or not story.get("scenes"):
        raise ArtifactError("请先保存本集分场剧本。")
    if phase == "estimate":
        estimate = a.get("director_estimate") or {}
        if (estimate.get("story_version") != story.get("version")
                or type(estimate.get("estimated_ms")) is not int or estimate["estimated_ms"] <= 0):
            raise ArtifactError("请先保存针对本版剧本的正整数毫秒估时。")
    elif phase == "layout":
        _require_ids(a.get("layout_specs"), layout_ids(a), "重要地点布局提示词")
    elif phase == "director":
        _require_ids(a.get("director_draft"), _scene_ids(a), "导演草稿")
        approved = a.get("approved_layouts") or {}
        _require_ids(approved, layout_ids(a), "已确认的地点平面图")
        expected = {sid: approved[lid] for sid in _scene_ids(a) if (lid := layout_id_for_scene(a, sid))}
        if (a.get("director_layout_revisions") or {}) != expected:
            raise ArtifactError("请用各重要地点已确认的当前平面图完成关联场次的导演草稿。")
        for scene in a["director_draft"].values():
            validate_takes(scene["shots"], state["request"]["production"])
    elif phase == "assets":
        selected = a.get("selected_variant_ids") or []
        variants = a.get("asset_variants") or {}
        if not isinstance(selected, list) or not set(selected) <= set(variants):
            raise ArtifactError("请明确选择已保存的本集资产变体。")
        if not set(variants) <= set(a.get("asset_specs") or {}):
            raise ArtifactError("每项资产变体都须具备当前版制作规格。")
        covered = {layout_id_for_scene(a, row["scene_id"]) for rid, row in variants.items()
                   if (row["required"] or rid in selected) and row.get("scene_id")
                   and a["asset_specs"][rid]["kind"] == "location"}
        if not set(layout_ids(a)) <= covered:
            raise ArtifactError("每个重要地点都需要一份基于已审平面图的无人环境全景，可供多个场次共用。")
    elif phase == "photography":
        from .episode_contracts import VideoGroups
        from .episode_v2_authoring import pair_is_current

        validate_groups(state, max_clips=max_clips)
        if pending := state["dialog"].get("pending_prompt_repairs"):
            raise ArtifactError("请先修正未保存的分段提示词：" + "、".join(pending))
        selected = state["dialog"].get("targets") or _segment_ids(a)
        if set(selected).intersection(_blocked_videos(a)):
            raise ArtifactError("请先修改所选段中被供应商拒绝的视频提示词，再提交首帧与成对提示词。")
        _require_ids(a.get("prompt_pairs"), _segment_ids(a), "成对提示词")
        for group in VideoGroups.model_validate(a["video_groups"]).groups:
            pair = a["prompt_pairs"][group.segment_id]
            if not pair_is_current(a, group, pair):
                raise ArtifactError(f"{group.segment_id} 的成对提示词必须绑定当前导演分镜、布局和实图。")


def submit(state, message, *, max_clips):
    _validate_submission(state, max_clips=max_clips)
    state["dialog"] = {**state["dialog"], "ready": True, "mode": "submitted",
                       "message": message.strip(), "production_approval": ""}
    state["dialog"].pop("gallery_revision", None)
    return {"status": "submitted", "stage": state["dialog"]["phase"]}


def dispatch_v2(state):
    return "creative_review" if state["dialog"].get("mode") == "reply" else "episode_handoff"


def _author(state, dialog, phase, *, feedback="", targets=None, revise=False):
    dialog = dict(dialog)
    dialog.pop("pending_prompt_repairs", None)
    return {**dialog, "phase": phase, "turn": dialog["turn"] + 1, "mode": "revise" if revise else "create",
            "feedback": feedback, "targets": targets, "ready": False, "message": "", "media_failure": False,
            "production_approval": "", "baseline": baseline(state["artifacts"]), "next_node": "creative_prepare",
            "regeneration_requests": [], "allow_source_rewrite": False, "revising_review": False,
            "user_record_id": ""}


def _produce(state, dialog, phase, targets=None):
    current = {**dialog, "phase": phase, "targets": targets, "mode": "produce", "ready": False,
               "media_failure": False, "next_node": "creative_production"}
    current.pop("media_error", None)
    current["production_approval"] = approval_digest({**state, "dialog": current})
    return current


def _review(dialog, phase, message):
    dialog = dict(dialog)
    dialog.pop("media_error", None)
    return {**dialog, "phase": phase, "mode": "review", "ready": True, "message": message,
            "media_failure": False, "next_node": "creative_review", "production_approval": ""}


def handoff(state):
    """提交校验已经在工具边界发生。独立节点持久化角色交接和媒体授权。"""
    a, dialog = state["artifacts"], state["dialog"]
    phase = dialog["phase"]
    over = (a["director_estimate"]["estimated_ms"] if phase == "estimate"
            else _duration_ms(a) if phase == "director" else 0)
    issue = ""
    if over > EPISODE_DIRECTOR_LIMIT_SECONDS * 1000:
        issue = f"导演估时为 {over / 1000:g} 秒，超过本集 {EPISODE_DIRECTOR_LIMIT_SECONDS} 秒上限。请缩短剧本或拆集后重新送审。"
    elif phase in {"estimate", "director"}:
        options = state["request"].get("production", {})
        target = options.get("total_duration_seconds")
        if target is not None:
            fixed = options.get("generated_segment_duration_seconds")
            if target > EPISODE_MAX_DURATION_MS // 1000:
                issue = f"指定交付时长为 {target} 秒，整集最多 {EPISODE_MAX_DURATION_MS // 1000} 秒。请缩短目标或拆集。"
            elif fixed and target % fixed:
                issue = f"指定的 {target} 秒无法按固定 {fixed} 秒排片。请使用 {fixed} 秒的整数倍。"
            elif target < 5 or target > MAX_CLIPS * (fixed or 15):
                issue = f"指定的 {target} 秒无法按当前段长排片。每段至少 5 秒，最多 {MAX_CLIPS} 个生成段。"
    if issue:
        from .episode_v2_authoring import photography_candidates
        dialog = _review(dialog, "story", issue)
        dialog["blocked_story"] = content_digest(a["story_spec"])
        return {"dialog": dialog, "creative_photography_candidates": photography_candidates(state, a),
                "artifacts": {"director_draft": {}, "director_layout_revisions": {},
                "director_storyboard": {}, "video_groups": {}, "prompt_pairs": {}, "approved_layouts": {},
                "approved_frames": {}}, "last_status": "running"}
    if phase == "estimate":
        dialog = _author(state, dialog, "layout" if layout_ids(a) else "director")
    elif phase in {"story", "director"}:
        dialog = _review(dialog, phase, dialog["message"])
    elif phase == "assets" and not _target_ids(state, "assets"):
        dialog = _review(dialog, "assets", "本集没有需要生成的资产图片，请确认摄影阶段可直接使用剧本与分镜。")
    elif phase in {"layout", "assets", "photography"}:
        media_phase = "frames" if phase == "photography" else phase
        dialog = _produce(state, dialog, media_phase, dialog.get("targets"))
    else:
        raise ArtifactError(f"当前阶段不能提交创作文本：{phase}")
    return {"dialog": dialog, "last_status": "running", "last_issues": []}


def _target_ids(state, stage):
    a = state["artifacts"]
    if stage == "layout" and a.get("story_spec"):
        return layout_ids(a)
    if stage in {"story", "director"} and a.get("story_spec"):
        return _scene_ids(a)
    if stage == "assets":
        selected = set(a.get("selected_variant_ids") or [])
        return [rid for rid, row in (a.get("asset_variants") or {}).items() if row["required"] or rid in selected]
    if stage in {"frames", "videos", "photography"}:
        return _segment_ids(a)
    return []


def _completed_images(state, phase):
    rows = state["artifacts"].get(ROW_KEYS[phase]) or {}
    result = {}
    for key in _target_ids(state, phase):
        row = rows.get(key) or {}
        image = row.get("image") or {}
        if not (row.get("revision") and image.get("s3_url") and image.get("asset_id")
                and image.get("content_sha256")):
            raise ArtifactError(f"缺少本轮实际图像回执：{key}")
        result[key] = row["revision"]
    return result


def _frame_basis(state):
    a = state["artifacts"]
    return content_digest([a.get("prompt_pairs"), a.get("first_frames")])


def _rejected_prompts(artifacts, *, legacy=False):
    """保留各段已被供应商拒绝的正文身份。重抽轮次和换首帧不会清除此记录。"""
    from chain_parallelism.video_worker.recovery import policy_rejection

    rejected = deepcopy(artifacts.get("rejected_video_prompts") or {})
    rows = (artifacts.get("render_manifest") or {}).get("segments") or {}
    plot = {s["segment_id"]: s for s in (artifacts.get("plot") or {}).get("segments", [])}
    for sid, row in rows.items():
        if policy_rejection(row.get("result") or {}, legacy=legacy):
            segment = row.get("segment") or plot.get(sid) or {}
            prompt = (segment.get("video_request") or {}).get("prompt") or segment.get("prompt")
            if not prompt and sid not in rejected:
                # 早期或恢复的简化回执可能只保留段号；首次观察时绑定同版成对词。
                prompt = (artifacts.get("prompt_pairs", {}).get(sid) or {}).get("video_prompt")
            if prompt:
                identity = content_digest(prompt.strip())
                versions = rejected.setdefault(sid, [])
                if identity not in versions:
                    versions.append(identity)
    return rejected


def _blocked_videos(artifacts, *, legacy=False):
    rejected = _rejected_prompts(artifacts, legacy=legacy)
    pairs = artifacts.get("prompt_pairs") or {}
    return [sid for sid in _segment_ids(artifacts)
            if content_digest((pairs.get(sid) or {}).get("video_prompt", "").strip()) in rejected.get(sid, [])]


def restore_reply_stage(state, dialog):
    """文字答疑结束后恢复实际中断的阶段及失败状态，已修改的内容须继续送审。"""
    if (dialog.get("revising_review") and not dialog.get("pending_prompt_repairs")
            and dialog.get("baseline") == baseline(state["artifacts"])
            and dialog.get("review_origin") in (*REVIEW_STAGES, "delivery")):
        return {**dialog, "phase": dialog["review_origin"], "media_failure": bool(
            dialog.get("review_origin_retry", dialog.get("media_failure")))}
    return dialog


def review_payload(state, task_id):
    from chain_parallelism.creative.dialog_media import editable_segments
    from chain_parallelism.creative.frame_audit import review_basis

    a, dialog = state["artifacts"], state["dialog"]
    phase = dialog["phase"]
    reply_only = dialog.get("mode") == "reply"
    if reply_only and not dialog.get("wait_reason"):
        restored = restore_reply_stage(state, dialog)
        if restored is not dialog:
            dialog, phase, reply_only = restored, restored["phase"], False
    retry = bool(dialog.get("media_failure"))
    blocked = phase == "story" and dialog.get("blocked_story") == content_digest(a.get("story_spec"))
    if not reply_only and not retry and phase not in REVIEW_STAGES:
        raise ArtifactError("本阶段不接受人工审批。")
    actions = ["revise", "cancel"] if reply_only or blocked else ["approve", "revise", "cancel"]
    goal = STOP_PHASE[state["request"]["production"].get("stop_after", "producer")]
    terminal = goal == phase and not (retry or blocked or reply_only)
    extra = {}
    extra["revision_targets"] = {stage: _target_ids(state, stage) for stage in
                                 ("story", "layout", "director", "assets", "photography", "videos")
                                 if STAGES.index(stage) <= STAGES.index(phase)
                                 and (stage != "layout" or _target_ids(state, "layout"))}
    if not reply_only:
        if phase in ROW_KEYS and not retry:
            _completed_images(state, phase)
        targets = _target_ids(state, phase)
        if phase == "videos" and retry:
            from chain_parallelism.video_worker.recovery import video_recovery_notice

            rows = (a.get("render_manifest") or {}).get("segments") or {}
            # Old interrupts bind the displayed categories and actions into their revision.
            legacy = not dialog.get("media_error")
            extra["video_recovery"] = video_recovery_notice(rows, legacy=legacy)
            rejected = _blocked_videos(a, legacy=legacy)
            if rejected:
                extra["policy_blocked_segments"] = rejected
                extra["revision_targets"] = {"photography": rejected, "videos": rejected}
                # 已审核拒绝的原输入不开放重抽。普通回调和归档失败可从各自原账本继续。
                targets = []
                remaining = []
                for sid in _segment_ids(a):
                    result = (rows.get(sid) or {}).get("result") or {}
                    if sid not in rejected and (result.get("status") != "succeeded" or result.get("error")):
                        remaining.append(sid)
                extra["recoverable_video_ids"] = remaining
                if not remaining:
                    actions.remove("approve")
                    extra["retry_needs_revision"] = True
        if targets and phase in {*ROW_KEYS, "videos"}:
            extra["target_ids"] = targets
            actions.append("regenerate")
        if phase == "frames" and not retry:
            actions.append("review_frames")
            extra["frame_segments"] = targets
            suggestions = {}
            for sid, issue in (a.get("frame_review_issues") or {}).items():
                frame = (a.get("first_frames") or {}).get(sid)
                pair = (a.get("prompt_pairs") or {}).get(sid)
                if frame and pair and issue["frame_revision"] == frame["revision"] and issue["basis"] == review_basis(pair):
                    suggestions[sid] = {**issue, "segment_id": sid}
            saved = a.get("frame_suggestions") or {}
            if saved.get("basis") == _frame_basis(state) and saved.get("items"):
                suggestions.update(saved["items"])
            if suggestions:
                extra["frame_suggestions"] = suggestions
                if any(row["suggestion"].strip() for row in suggestions.values()):
                    actions.append("apply_suggestions")
        if (phase == "videos" or phase == "delivery" and retry) and goal == "delivery":
            sources = editable_segments(a)
            if sources:
                extra["editable_segments"] = sources
                if retry:
                    actions.append("deliver_selected")
                    extra.update(deliverable_segments=[r["segment_id"] for r in sources],
                                 planned_segments=_segment_ids(a))
                if len(sources) == len(_segment_ids(a)):
                    actions.append("deliver_edited")
    else:
        extra["reply_only"] = True
        if dialog.get("wait_reason") == "stage_blocked":
            extra.update(wait_reason="stage_blocked", failure=dialog["failure"],
                         retry_text="沿用上次要求，重试本阶段未完成的保存。"+dialog["failure"]["hint"])
    if not reply_only:
        review_failure(dialog, actions, extra)
    message = dialog.get("message") or f"{LABELS[phase]}已准备好，请审阅。"
    if extra.get("policy_blocked_segments"):
        message += " 请修改以下被供应商审核拒绝的分段视频提示词后重新审阅：" + "、".join(extra["policy_blocked_segments"]) + "。"
    if phase == "delivery" and retry and extra.get("editable_segments"):
        limit = dialog.get("delivery_max_duration_ms") or legacy_delivery_limit_ms(state["request"].get("task_id"))
        message += f" 可重新选择源片或调整删除区间。交付以成片实测时长为准，上限为 {limit // 1000} 秒。"
    number = dialog.get("round", 0) + 1
    history = [*dialog.get("history", []), {"role": "assistant", "text": message, "stage": phase, "round": number}]
    revision = content_digest([phase, number, message, approval_digest(state), actions,
                               a.get(ROW_KEYS.get(phase, "")), a.get("render_manifest"), extra])
    if versions := available_image_revisions(a, extra["revision_targets"]):
        extra["image_revisions"] = versions
    return {"kind": "chapter_review", "workflow": "episode_v2", "task_id": task_id, "stage": phase,
            "revision": revision, "message": message, "round": number, "history": history,
            "actions": actions, "terminal": terminal, "retry": retry, **extra}


def apply_reply(state, payload, reply, *, max_clips=MAX_CLIPS):
    from chain_parallelism.orchestration.review_contract import (
        approved_edits,
        validate_resume_reply,
    )

    validate_resume_reply(payload, reply)
    phase, action = payload["stage"], reply.action
    a, dialog = state["artifacts"], deepcopy(state["dialog"])
    dialog.pop("gallery_revision", None)
    dialog.pop("image_revision_requests", None)
    dialog.pop("portrait_text_only_ids", None)
    labels = {"approve": "确认并继续", "cancel": "结束本次创作", "regenerate": "按当前方案重新生成所选素材",
              "review_frames": "请 AI 查看实际首帧", "apply_suggestions": "采纳所选首帧建议并重画",
              "deliver_edited": "按标记区间剪辑交付", "deliver_selected": "按原顺序交付所选成功片段"}
    label = reply.text.strip() if action in {"revise", "review_frames"} and reply.text.strip() else labels[action]
    if action == "approve" and payload["retry"]:
        label = "恢复本次制作"
    selected = reply.segment_ids or reply.target_ids
    if selected:
        label += "（" + "、".join(selected) + "）"
    dialog.update(phase=phase, media_failure=payload["retry"],
                  history=[*payload["history"], {"role": "user", "text": label, "stage": phase,
                                                "round": payload["round"]}], round=payload["round"],
                  ready=False, message="", production_approval="", allow_source_rewrite=False)
    update = {"last_status": "running", "last_issues": []}
    if dialog.pop("wait_reason", None):
        dialog.pop("failure", None)
        dialog.pop("blocked_mode", None)
        dialog.pop("validation_rejections", None)
    if action == "cancel":
        dialog.pop("media_error", None)
        dialog.update(mode="done", next_node=END)
        update["last_status"] = "cancelled"
    elif action == "review_frames":
        dialog.update(mode="inspect", targets=selected or payload["frame_segments"], feedback=reply.text,
                      next_node="episode_inspect")
    elif (action == "revise" and payload.get("wait_reason") == "stage_blocked"
          and reply.text == payload["retry_text"] and not (reply.target_ids or reply.target_stage or reply.gallery_revision)):
        # 同一条版本绑定的 revise 恢复原编辑范围；已有成功产物、局部编辑目标及用户要求继续生效。
        source = state["dialog"]
        for key in ("gallery_revision", "image_revision_requests"):
            if key in source:
                dialog[key] = deepcopy(source[key])
        dialog.update(turn=dialog["turn"] + 1, mode=source["blocked_mode"], next_node="creative_prepare",
                      allow_source_rewrite=source.get("allow_source_rewrite", False))
    elif action in {"revise", "apply_suggestions"}:
        target_phase = reply.target_stage or AUTHOR_PHASE.get(phase, phase)
        if target_phase == "videos":
            target_phase = "photography"
        if target_phase not in GOALS or STAGES.index(target_phase) > STAGES.index(phase):
            raise ArtifactError("修改范围必须属于当前或先前的创作阶段。")
        if target_phase == "layout" and not layout_ids(a):
            raise ArtifactError("当前剧本只有独立过场。如需建立地点平面图，请先修改分场剧本。")
        if action == "apply_suggestions":
            suggestions = payload["frame_suggestions"]
            targets = selected or [key for key, row in suggestions.items() if row["suggestion"].strip()]
            feedback = "根据本次已确认建议，修订下列段的首帧词并重新出图。\n" + "\n".join(
                f"{key}：{suggestions[key]['suggestion']}" for key in targets)
        else:
            targets = reply.target_ids or payload.get("policy_blocked_segments") or None
            if targets and not set(targets) <= set(_target_ids(state, target_phase)):
                raise ArtifactError("指定对象不属于当前版本的修改阶段。")
            feedback = reply.text
        records = deepcopy(state.get("records") or {})
        record_id = f"rec_dialog_{payload['round']}"
        while record_id in records:
            record_id += "_reply"
        records[record_id] = {"raw_text": feedback, "received_at": datetime.now(UTC).isoformat(),
                              "content_role": "task_instruction", "attachment_refs": [], "supersedes_refs": []}
        update["records"] = records
        dialog = _author(state, dialog, target_phase, feedback=feedback, targets=targets, revise=True)
        if reply.gallery_revision:
            revisions = available_image_revisions(a, payload["revision_targets"])
            if requests := reply.gallery_revision.image_requests(revisions):
                dialog["image_revision_requests"] = requests
            gallery = reply.gallery_revision.model_dump()
            dialog["gallery_revision"] = {**gallery, "before": _gallery_inputs(a, gallery)}
        dialog.update(user_record_id=record_id, allow_source_rewrite=reply.allow_source_rewrite,
                      revising_review=not payload.get("reply_only"), review_origin=phase,
                      review_origin_retry=payload["retry"])
        requests = dialog.get("image_revision_requests") or {}
        redraws = [key for key, req in requests.items() if req["mode"] == "regenerate" and not req["note"].strip()]
        if redraws:
            media_phase = "frames" if target_phase == "photography" else "assets"
            update["artifacts"] = _regenerate(a, media_phase, redraws, requests=requests, references=state.get("creative_references"))
            dialog["regeneration_requests"] = [f"{media_phase}:{key}" for key in redraws]
            if set(redraws) == set(targets or []):
                dialog.pop("gallery_revision", None)
                dialog = _produce({**state, "artifacts": {**a, **update["artifacts"]}}, dialog, media_phase, redraws)
        if action == "apply_suggestions":
            # 即使修订词与旧词一致，用户仍明确要求将选中的首帧重画一次。
            update["artifacts"] = _regenerate(a, "frames", targets)
            dialog["regeneration_requests"] = ["frames:" + key for key in targets]
        if target_phase == "assets" and dialog.get("next_node") == "creative_prepare":
            from .portrait_revision import portrait_feedback
            if portrait_feedback(a, dialog):
                dialog["next_node"] = "episode_portrait_revision"
    elif action == "regenerate":
        update["artifacts"] = _regenerate(a, phase, selected, references=state.get("creative_references"))
        dialog = _produce({**state, "artifacts": {**a, **update["artifacts"]}}, dialog, phase, selected)
    elif action in {"deliver_selected", "deliver_edited"}:
        if action == "deliver_selected":
            dialog["delivery_segments"] = [k for k in payload["deliverable_segments"] if k in selected]
        else:
            dialog.pop("delivery_segments", None)
        if reply.edits:
            dialog["delivery_edits"] = approved_edits(payload["editable_segments"], reply.edits)
        else:
            dialog.pop("delivery_edits", None)
        if phase != "delivery" or any(dialog.get(k) != state["dialog"].get(k)
                                      for k in ("delivery_segments", "delivery_edits")):
            dialog["delivery_max_duration_ms"] = EPISODE_MAX_DURATION_MS
        dialog = _produce(state, dialog, "delivery")
    elif payload["retry"]:
        # 混合失败仅恢复允许重试的单元。整批图片可恢复时仍需执行依赖它们的衍生图。
        targets = payload.get("recoverable_video_ids")
        if error := payload.get("media_error"):
            if any(not item["retryable"] for item in error["failed_items"]):
                targets = [item["id"] for item in error["failed_items"] if item["retryable"]]
        dialog = _produce(state, dialog, phase, targets)
    else:
        approved = {}
        if phase == "layout":
            approved["approved_layouts"] = _completed_images(state, phase)
        elif phase == "director":
            approved["director_storyboard"] = deepcopy(a["director_draft"])
        elif phase == "assets":
            from .episode_v2_authoring import photography_candidates, restore_photography
            candidates = photography_candidates(state, a)
            if candidates:
                update["creative_photography_candidates"] = candidates
                approved.update(restore_photography(state, max_clips=max_clips))
        elif phase == "frames":
            approved["approved_frames"] = _completed_images(state, phase)
        if approved:
            update["artifacts"] = approved
        approved_state = {**state, "artifacts": {**a, **approved}}
        if payload["terminal"] and phase == "frames" and state["request"]["production"]["stop_after"] == "plot":
            dialog = _produce(approved_state, dialog, "videos")
        elif payload["terminal"]:
            dialog.update(mode="done", next_node=END)
            update["last_status"] = "completed"
        elif phase == "frames":
            dialog = _produce(approved_state, dialog, "videos")
        elif phase == "videos":
            dialog.pop("delivery_segments", None)
            dialog.pop("delivery_edits", None)
            dialog["delivery_max_duration_ms"] = EPISODE_MAX_DURATION_MS
            dialog = _produce(approved_state, dialog, "delivery")
        elif phase == "assets" and approved.get("video_groups") and set(approved["prompt_pairs"]) == set(
                _segment_ids(approved_state["artifacts"])) and not _blocked_videos(approved_state["artifacts"]):
            dialog = _produce(approved_state, dialog, "frames")
        else:
            next_phase = {"story": "estimate", "layout": "director", "director": "assets",
                          "assets": "photography"}[phase]
            dialog = _author(approved_state, dialog, next_phase)
    rejected = _rejected_prompts(a)
    if rejected and rejected != a.get("rejected_video_prompts"):
        update.setdefault("artifacts", {})["rejected_video_prompts"] = rejected
    return {**update, "dialog": dialog}


def _regenerate(artifacts, phase, targets, *, requests=None, references=None):
    from .episode_image_revision import bind_image_revision

    if phase == "videos" and set(targets).intersection(_blocked_videos(artifacts)):
        raise ArtifactError("供应商已拒绝当前视频提示词。请修改该段视频提示词并重新审阅。")
    counters = deepcopy(artifacts.get("dialog_regenerations") or {})
    group = {"layout": "layouts", "assets": "images", "frames": "frames", "videos": "videos"}[phase]
    versions = counters.setdefault(group, {})
    update = {"dialog_regenerations": counters}
    for key in targets:
        versions[key] = versions.get(key, 0) + 1
        if phase in {"assets", "frames"}:
            field = "asset_variants" if phase == "assets" else "prompt_pairs"
            row = (artifacts.get(ROW_KEYS[phase]) or {}).get(key) or {}
            request = (requests or {}).get(key)
            image = row.get("image")
            previous = (artifacts.get(field) or {}).get(key) or {}
            if (not request and isinstance(image, dict)
                    and (previous.get("image_revision") or image.get("source_type") == "uploaded")):
                request = {"mode": "regenerate", "base_revision": row.get("revision")}
            if request:
                operation = bind_image_revision(artifacts, key, request)
                items = update.setdefault(field, artifacts[field].copy())
                items[key] = {**items[key], "image_revision": operation}
            elif previous.get("image_revision"):
                items = update.setdefault(field, artifacts[field].copy())
                items[key] = {**previous, "image_revision": {"mode": "regenerate", "base": previous["image_revision"]["base"]}}
            if phase == "frames" and key in (artifacts.get("opening_edit_bases") or {}):
                bases = update.setdefault("opening_edit_bases", artifacts["opening_edit_bases"].copy())
                bases.pop(key, None)
        if phase == "assets" and artifacts["asset_specs"][key]["kind"] == "location":
            if "asset_variants" not in update:
                update["asset_variants"] = artifacts["asset_variants"].copy()
            update["asset_variants"][key] = {**update["asset_variants"][key],
                                              "layout_prompt_version": scene_layout_version(references)}
    return update


def queue_regeneration(state, kind, item_id):
    dialog = state["dialog"]
    if item_id in (dialog.get("image_revision_requests") or {}):
        raise ArtifactError("所选图片已指定操作。按逐项意见保存修图指令或完整重生提示词。")
    phase = {"layout": "layout", "assets": "assets", "photography": "videos" if kind == "video" else "frames"}.get(
        dialog["phase"])
    if phase is None or kind == "video" and phase != "videos":
        raise ArtifactError("本轮没有对应类型的已审素材。")
    if failed_redraw(dialog, phase, item_id):
        raise ArtifactError("该素材不能按原方案重抽，请先修改相关内容并重新审阅。")
    if (dialog.get("gallery_revision") or {}).get("kind") == "frames" and phase == "videos":
        raise ArtifactError("本轮选中的是首帧，请修订或重抽对应首帧。")
    if item_id not in _target_ids(state, phase) or dialog.get("targets") and item_id not in dialog["targets"]:
        raise ArtifactError("重抽对象不属于本轮允许修改的范围。")
    key = phase + ":" + item_id
    requests = dialog.setdefault("regeneration_requests", [])
    if key in requests:
        raise ArtifactError("本轮已登记该对象重抽。")
    state["artifacts"].update(_regenerate(state["artifacts"], phase, [item_id], references=state.get("creative_references")))
    requests.append(key)
    return {"status": "queued_for_review", "stage": phase, "item_id": item_id}


async def inspect_node(state, runtime: Runtime, writer: StreamWriter, config: RunnableConfig):
    from chain_parallelism.creative.episode_v2_roles import inspect_frames

    dialog = state["dialog"]
    if dialog.get("mode") != "inspect" or dialog["phase"] != "frames":
        raise ArtifactError("查看实际首帧需要用户明确发起。")
    targets = dialog["targets"]
    try:
        items = await inspect_frames(state, runtime, writer, config, segment_ids=targets)
        if set(items) != set(targets) or any(not isinstance(row.get("suggestion"), str)
                                            for row in items.values()):
            raise ArtifactError("首帧审查回执须逐段对应用户选择。")
    except Exception:
        return {"dialog": _review(dialog, "frames", "AI 查看首帧未完成。可重试查看或继续人工审阅。"),
                "last_issues": [{"kind": "frame_inspection_failed", "message": "未取得本轮完整看图回执。"}]}
    result = {"basis": _frame_basis(state), "items": items}
    await runtime.context.reporter.put_artifact("frame_suggestions", result, stage="creative")
    return {"artifacts": {"frame_suggestions": result}, "dialog": _review(dialog, "frames",
            "AI 已查看所选首帧。可采纳建议重新出图，也可自行修改或确认继续。")}


async def render(state, runtime, writer, config):
    from chain_parallelism.creative.dialog_media import require_production_approval
    from chain_parallelism.creative.episode_v2_media import run_episode_media
    from chain_parallelism.execution import UnitFailed

    require_production_approval(state)
    dialog = state["dialog"]
    phase = dialog["phase"]
    try:
        targets = dialog.get("targets")
        if phase == "videos" and (blocked := _blocked_videos(state["artifacts"])):
            targets = [sid for sid in targets or _segment_ids(state["artifacts"]) if sid not in blocked]
            if not targets:
                raise ArtifactError("供应商已拒绝当前视频提示词。请修改并重新审阅。")
        output = await run_episode_media(state, runtime, writer, config, phase=MEDIA_PHASES[phase],
                                         targets=targets)
    except UnitFailed as exc:
        if phase == "videos":
            artifacts = exc.output.setdefault("artifacts", {})
            rejected = _rejected_prompts({**state["artifacts"], **artifacts})
            if rejected:
                artifacts["rejected_video_prompts"] = rejected
        raise
    except ValueError as exc:
        raise UnitFailed(str(exc), {"last_status": "partial", "last_issues": [
            {"kind": "media_preflight", "message": str(exc)}]}) from exc
    if phase == "videos" and output.get("last_task") == "plot":
        output.update(dialog={**dialog, "mode": "done", "production_approval": ""}, last_status="completed")
    elif phase != "delivery":
        message = f"{LABELS[phase]}已生成，请查看本次实际产物。"
        if phase == "assets" and (corrected := dialog.get("portrait_text_only_ids")):
            names = "、".join(state["artifacts"]["asset_specs"][key]["name"] for key in corrected)
            message = f"{names} 的人物说明已核对，沿用本次所审图片。请查看本轮资产。"
        output["dialog"] = _review(dialog, phase, message)
        if phase == "frames":
            output["dialog"]["next_node"] = "episode_frame_audit"
    # 字幕交付在下一持久节点执行，需沿用 delivery 对已选片段的原许可。
    return output


def finish(state):
    return {"last_status": "completed", "last_issues": [],
            "dialog": {**state["dialog"], "mode": "done", "ready": False, "production_approval": "",
                       "next_node": END}}
