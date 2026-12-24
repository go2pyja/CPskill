"""审阅模式的媒体边界；只计算状态与依赖，不调用模型、供应商或存储。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from copy import deepcopy

from chain_parallelism.creative import episode_v2_workflow as v2
from chain_parallelism.creative.artifacts import content_digest, segment_digest
from chain_parallelism.creative.character_image import was_standalone_character
from chain_parallelism.creative.episode_dialog import enabled as episode_enabled
from chain_parallelism.creative.image_prompt import final_image_input
from chain_parallelism.creative.media_outcome import from_failure


def effective_stop(state):
    """冻结请求表示最终目标，当前审阅阶段仅限制这次执行能走到哪里。"""
    production = state.get("request", {}).get("production") or {}
    stop = production.get("stop_after", "producer")
    if production.get("interaction_mode", "auto") != "review":
        return stop
    phase = (state.get("dialog") or {}).get("phase")
    if v2.enabled(state):
        return v2.effective_stop(state)
    if episode_enabled(state):
        if phase in {"character_image_plan", "character_image"}:
            if production.get("initial_goal") != "character_image":
                raise ValueError("dialog_phase_invalid: 当前章节没有单张角色图目标。")
            return "image_prompts" if phase == "character_image_plan" else "media_worker"
        stages = {"story": "producer", "preview": "storyboard", "images": "media_worker",
                  "video_plan": "plot", "videos": "plot" if stop == "plot" else "video_worker",
                  "delivery": "video_concat"}
        goals = {**dict.fromkeys(("producer", "outline", "bible", "story"), "story"),
                 **dict.fromkeys(("segment_plan", "storyboard", "image_prompts"), "preview"),
                 "media_worker": "images", "plot": "videos", "video_worker": "videos", "video_concat": "delivery"}
        if phase not in stages:
            raise ValueError("dialog_phase_invalid: 单集审阅阶段不存在。")
        if stop not in goals or tuple(stages).index(phase) > tuple(stages).index(goals[stop]):
            raise ValueError("dialog_goal_exceeded: 当前阶段超出单集任务的停止点。")
        return stages[phase]
    stops = {"story": "producer", "plan": "storyboard", "images": "media_worker",
             "videos": "video_worker", "delivery": "video_concat"}
    if phase not in stops:
        raise ValueError("dialog_phase_invalid: 审阅阶段不存在，不能执行媒体制作。")
    goals = {**dict.fromkeys(("producer", "outline", "bible", "story"), 0),
             **dict.fromkeys(("segment_plan", "storyboard", "image_prompts"), 1),
             "media_worker": 2, "plot": 2, "video_worker": 3, "video_concat": 4}
    if stop not in goals or tuple(stops).index(phase) > goals[stop]:
        raise ValueError("dialog_goal_exceeded: 当前阶段超出原请求的最终停止点。")
    return "plot" if phase == "images" and stop == "plot" else stops[phase]


def regeneration_counters(artifacts):
    """显式重抽轮次属于创作意图；0 与未设置相同，不改变旧付费任务身份。"""
    raw = artifacts.get("dialog_regenerations") or {}
    if not isinstance(raw, Mapping) or set(raw) - {"images", "videos"}:
        raise ValueError("dialog_regenerations_invalid: 重抽记录格式错误。")
    result = {}
    for kind, pattern in (("images", r"(?:character|location|prop)_[1-9][0-9]*"),
                          ("videos", r"segment_[1-9][0-9]*")):
        values = raw.get(kind) or {}
        if not isinstance(values, Mapping):
            raise ValueError("dialog_regenerations_invalid: 重抽记录必须按资源 ID 保存。")
        selected = {}
        for key, value in values.items():
            if (not isinstance(key, str) or not re.fullmatch(pattern, key)
                    or type(value) is not int or value < 0):
                raise ValueError("dialog_regenerations_invalid: 重抽轮次必须是非负整数。")
            if value:
                selected[key] = value
        if selected:
            result[kind] = selected
    return result


def editable_segments(artifacts):
    """只接受当前封版已成功归档的视频，源身份同时绑定输入、实际对象与远端回执。"""
    seal = artifacts.get("video_seal") or {}
    rows = (artifacts.get("render_manifest") or {}).get("segments") or {}
    sources = []
    for sid in seal.get("segment_ids", []):
        row = rows.get(sid) or {}
        video = row.get("result") or {}
        archive = row.get("input_digest")
        uri = video.get("s3_url") or ""
        duration = video.get("duration_seconds")
        if (not isinstance(archive, str) or not re.fullmatch(r"[a-f0-9]{64}", archive)
                or not isinstance(uri, str) or not uri.startswith("s3://")
                or row.get("spec_digest") != seal["segment_digests"].get(sid)
                or video.get("segment_id") != sid or video.get("status") != "succeeded"
                or video.get("error") or type(duration) is not int or duration <= 0):
            continue
        source = content_digest({"input_digest": archive, "s3_url": uri, "task_id": video.get("task_id")})
        sources.append({"segment_id": sid, "source_revision": source,
                        "archive_revision": archive, "duration_ms": duration * 1000})
    return sources


def approval_digest(state):
    """确认绑定当前阶段与完整创作意图；媒体进度变化不会使同次确认失效。"""
    from chain_parallelism.production import ProductionOptions

    if v2.enabled(state):
        return v2.approval_digest(state)
    artifacts = state.get("artifacts") or {}
    options = ProductionOptions.model_validate(state.get("request", {}).get("production") or {})
    # 默认数值可能先保存为 900、恢复后验证为 900.0；对补齐默认值的完整 DTO
    # 再验证一次，保证确认摘要不被等价数字表示或省略的默认字段改变。
    production = ProductionOptions.model_validate(options.model_dump()).model_dump()
    phase = (state.get("dialog") or {}).get("phase")
    # 旧审阅回执未包含本轮目标字段；默认值不能改变等待中的历史确认摘要。
    if production.get("initial_goal") == "episode":
        production.pop("initial_goal")
    if episode_enabled(state):
        if phase in {"character_image_plan", "character_image"}:
            from chain_parallelism.creative.character_image import standalone_character_seal

            seal = standalone_character_seal(state)
            rid = state["dialog"]["character_asset_id"]
            return content_digest({"phase": phase, "production": production, "character": seal,
                "round": regeneration_counters(artifacts).get("images", {}).get(rid, 0)})
        # 图片授权不含正在变化的生成结果。视频授权绑定用户逐段看到的图、文和次序。
        names = ["story_spec", "director_storyboard", "video_groups", "asset_specs", "image_seal"]
        if phase in {"video_plan", "videos", "delivery"}:
            names.extend(("image_bindings", "video_plan", "video_seal"))
        dependencies = {name: artifacts.get(name) for name in names}
        if phase == "delivery":
            selected = state["dialog"].get("delivery_segments")
            if selected:
                dependencies["delivery_segments"] = selected
            if state["dialog"].get("delivery_edits"):
                dependencies["delivery_edits"] = state["dialog"]["delivery_edits"]
            rows = (artifacts.get("render_manifest") or {}).get("segments") or {}
            dependencies["inputs"] = {sid: {key: row.get("result", {}).get(key)
                for key in ("segment_id", "status", "s3_url", "video_url", "task_id")}
                for sid, row in rows.items()}
        return content_digest({"phase": phase, "production": production, "artifacts": dependencies,
            "uploads": state.get("request", {}).get("reference_images") or [],
            "regenerations": regeneration_counters(artifacts)})
    # 原合同的中断 revision 和制作授权使用当时的字段集合。
    production.pop("review_workflow", None)
    return content_digest({
        "phase": (state.get("dialog") or {}).get("phase"),
        "production": production,
        "artifacts": {name: artifacts.get(name) for name in
                      ("story_spec", "asset_specs", "shot_plan", "storyboard_seal")},
        "regenerations": regeneration_counters(artifacts),
    })


def require_production_approval(state):
    """程序校验用户确认，不允许模型封版或修改 phase 自行放行付费制作。"""
    if (state.get("request", {}).get("production") or {}).get("interaction_mode", "auto") != "review":
        return
    dialog = state.get("dialog") or {}
    media_phases = v2.MEDIA_PHASES if v2.enabled(state) else {"images", "videos", "delivery", "character_image"}
    if dialog.get("phase") not in media_phases or (v2.enabled(state) and dialog.get("mode") != "produce"):
        raise ValueError("dialog_approval_required: 当前审阅阶段不允许媒体制作。")
    effective_stop(state)
    if dialog.get("production_approval") != approval_digest(state):
        raise ValueError("dialog_approval_required: 请先确认当前版本，再执行媒体制作。")


def media_failure_update(state, output):
    """受控媒体失败回到审阅；保留任务证据，不将异常原文放进对话提示。"""
    result = deepcopy(output)
    result.pop("video_failures", None)
    result["last_status"] = "partial"
    result.setdefault("last_issues", [{"kind": "media_failure", "message": "本阶段媒体制作未完成，请审阅后恢复或修改。"}])
    result["dialog"] = {**deepcopy(state.get("dialog") or {}), "mode": "review", "ready": True,
        "media_failure": True, "production_approval": "",
        "message": "本阶段制作未完成，已保留成功结果与原任务记录。可提出修改意见，或重新执行本阶段以恢复原任务。"}
    result["dialog"].pop("media_error", None)
    if error := from_failure(output, state=state):
        result["dialog"].update(media_error=error, message=error["message"])
        result["last_issues"] = [{"kind": "media_failure", "message": error["message"]}]
    return result


def _changed_images(before, after):
    old_specs, new_specs = before.get("asset_specs") or {}, after.get("asset_specs") or {}
    old_rounds = regeneration_counters(before).get("images", {})
    new_rounds = regeneration_counters(after).get("images", {})
    old_style = (before.get("story_spec") or {}).get("visual_style")
    new_style = (after.get("story_spec") or {}).get("visual_style")
    changed = set()
    for key in set(old_specs) | set(new_specs):
        old, new = old_specs.get(key), new_specs.get(key)
        if old_rounds.get(key, 0) != new_rounds.get(key, 0):
            changed.add(key)
            continue
        old_input, new_input = final_image_input(old), final_image_input(new)
        if old_input or new_input:
            if old_input != new_input:
                changed.add(key)
        elif content_digest(old) != content_digest(new) or (old_style != new_style and not was_standalone_character(before, key)):
            changed.add(key)
    return changed


def _preserve_image_identity(before, after, changed):
    """同一资源的实际输入若曾出现，继续使用原有账本键，包括尚未拿到回执的请求。"""
    cache = after.get("dialog_media_cache") or {}
    old_style = (before.get("story_spec") or {}).get("visual_style", "")
    new_style = (after.get("story_spec") or {}).get("visual_style", "")
    for rid, spec in (before.get("asset_specs") or {}).items():
        new = (after.get("asset_specs") or {}).get(rid)
        old_digest = content_digest(spec)
        if old_style == new_style and old_digest == content_digest(new):
            continue
        input_key = final_image_input(spec)
        if input_key:
            style = "" if was_standalone_character(before, rid) else old_style
            cache.setdefault("image_identity_seeds", {}).setdefault(rid, {}).setdefault(
                input_key, {"spec": old_digest, "style": style})
            after["dialog_media_cache"] = cache
        if rid not in changed and new:
            for source in (after.get("render_manifest") or {}, cache):
                row = (source.get("images") or {}).get(rid)
                if row and row.get("spec_digest") == old_digest:
                    row["spec_digest"] = content_digest(new)


def _changed_videos(before, after, images):
    key_name = _plan_key(after)
    old_plans, new_plans = before.get(key_name) or {}, after.get(key_name) or {}
    old_rounds = regeneration_counters(before).get("videos", {})
    new_rounds = regeneration_counters(after).get("videos", {})
    changed = set()
    for key in set(old_plans) | set(new_plans):
        old_digest, new_digest = _segment_digest(before, key), _segment_digest(after, key)
        if (key not in old_plans or key not in new_plans
                or old_digest is None or new_digest is None or old_digest != new_digest
                or old_rounds.get(key, 0) != new_rounds.get(key, 0)
                or images.intersection(_plan_assets(new_plans[key]))):
            changed.add(key)
    return changed


def _segment_digest(artifacts, key):
    """故事先改、分镜稍后补齐是合法中间态；缺少依赖时只标脏，不中断成功保存。"""
    try:
        if _plan_key(artifacts) == "video_plan":
            from .episode_artifacts import episode_segment_digest

            return episode_segment_digest(artifacts, key)
        return segment_digest(artifacts, key)
    except (KeyError, TypeError, IndexError, AttributeError, ValueError):
        return None


def _plan_key(artifacts):
    return "video_plan" if (artifacts.get("story_spec") or {}).get("schema_version") == 3 else "shot_plan"


def _plan_assets(plan):
    if "bindings" in plan:
        return [binding["resource_id"] for binding in plan["bindings"]]
    return plan.get("asset_ids", [])


def invalidate_dialog_media(before_artifacts, after_artifacts):
    """返回完整新产物：失效项不再显示为当前结果，旧账本证据留作复用。

    state 的产物 reducer 只合并顶层键，因此清除项必须显式写 None，不能 pop。
    私有 dialog_media_cache 不进入模型读取视图；生产仅按完整输入摘要复用其中记录。
    """
    before, after = before_artifacts or {}, deepcopy(after_artifacts or {})
    images = _changed_images(before, after)
    _preserve_image_identity(before, after, images)
    videos = _changed_videos(before, after, images)
    plan_key = _plan_key(after)
    if plan_key == "video_plan":
        # 逻辑 ID 可重复使用，引用旧图片字节的槽位必须立即退出当前审阅投影。
        if images and after.get("image_bindings"):
            after["image_bindings"] = {key: group for key, group in after["image_bindings"].items()
                    if not images.intersection(_plan_assets(group))}
        if videos or images:
            after["video_seal"] = None
        if after.get("image_seal"):
            from .episode_artifacts import require_image_seal

            try:
                require_image_seal(after)
            except ValueError:
                after["image_seal"] = None
    if not images and not videos:
        return after
    previous = before.get("render_manifest") or {}
    if previous:
        cache = after.get("dialog_media_cache") or {}
        for name in ("images", "segments"):
            cache[name] = {**cache.get(name, {}), **previous.get(name, {})}
        for rid, row in (after.get("render_manifest") or {}).get("images", {}).items():
            if rid not in images:
                cache["images"][rid] = deepcopy(row)
        after["dialog_media_cache"] = cache
    manifest = deepcopy(after.get("render_manifest") or previous)
    if manifest:
        manifest.update(status="stale", concat=None)
        manifest["images"] = {key: row for key, row in manifest.get("images", {}).items()
                              if key not in images}
        manifest["segments"] = {key: row for key, row in manifest.get("segments", {}).items()
                                if key not in videos}
        manifest["asset_versions"] = {key: content_digest(row)
                                      for key, row in (after.get("asset_specs") or {}).items()}
        manifest["segment_versions"] = {
            key: _segment_digest(after, key) or content_digest({"incomplete": True,
                "story": after.get("story_spec"), "plan": plan})
            for key, plan in (after.get(plan_key) or {}).items()}
        after["render_manifest"] = manifest
    # 清除被替换的动态结果以及旧聚合中的对应项，保留未受影响的成品。
    for key, raw in list(after.items()):
        if not isinstance(raw, Mapping):
            continue
        if key.startswith(("image_", "failure_")) and raw.get("resource_id") in images:
            after[key] = None
        if key.startswith("video_") and raw.get("segment_id") in videos:
            after[key] = None
    media = after.get("media_worker")
    if isinstance(media, Mapping) and images:
        media = deepcopy(media)
        for name in ("resources", "images", "errors"):
            if isinstance(media.get(name), list):
                media[name] = [row for row in media[name]
                               if not isinstance(row, Mapping) or row.get("resource_id") not in images]
        after["media_worker"] = media
    output = after.get("video_worker")
    if isinstance(output, Mapping) and videos:
        output = deepcopy(output)
        output["videos"] = [row for row in output.get("videos", []) if row.get("segment_id") not in videos]
        output["total"] = len(after.get(plan_key) or {})
        output["completed"] = sum(row.get("status") == "succeeded" for row in output["videos"])
        after["video_worker"] = output
    # 计划正文仍可从 shot_plan 读；实际请求必须在新图绑定后重新编译。
    after.update(plot=None, subtitles=None, video_concat=None)
    return after
