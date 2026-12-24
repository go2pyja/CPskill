"""单集审阅的纯函数。剧本、导演分镜、图片封版和视频封版分别校验。"""

from __future__ import annotations

from decimal import Decimal
from itertools import pairwise
from urllib.parse import urlsplit

from chain_parallelism.api_services.video_routes import allowed_segment_seconds
from chain_parallelism.config import MAX_CONCAT_CLIPS
from chain_parallelism.media_worker.uploads import is_cdn_upload

from .artifacts import ArtifactError, _copy, _next_version, _validate_sources, content_digest
from .contracts import AssetSpec
from .episode_contracts import (
    DirectorScene,
    EpisodeStory,
    ImageBinding,
    StoryEmotionCurve,
    VideoGroups,
    VideoPlanInput,
)
from .episode_timing import round_seconds
from .video_prompt import validate_final_prompt, validate_opening_blocking


def save_episode_story(artifacts, payload, expected_version=0, *, records=None, allow_source_rewrite=False,
                       character_asset_id=None, emotion_points=None):
    """保存本集的剧本事实；分配时长和组段属于后续的导演工作。"""
    result = _copy(artifacts)
    old = result.get("story_spec") or {}
    version = _next_version(old, expected_version)
    story = EpisodeStory.model_validate(payload)
    # 角色先行时，以本章实际资产 ID 关联人物小传。沿用原名可自动绑定，改名仍能显式引用。
    assets = result.get("asset_specs") or {}
    chosen = [key for key, row in (result.get("asset_variants") or {}).items() if row.get("portrait_version_id")]
    for source_id in chosen or ([character_asset_id] if character_asset_id else []):
        source = assets.get(source_id)
        if not source or source["kind"] != "character":
            raise ArtifactError("本章没有这张角色图对应的人物资产。")
        linked_names = {source["name"]}
        linked_names.update(actor["name"] for actor in old.get("characters", [])
                            if actor.get("asset_id") == source_id)
        if source_id in chosen and any(actor.name in linked_names and actor.asset_id not in {None, source_id}
                                       for actor in story.characters):
            raise ArtifactError(f"{source['name']} 的已选定妆图绑定为 {source_id}。")
        story = story.model_copy(update={"characters": [
            actor.model_copy(update={"asset_id": source_id})
            if actor.name in linked_names and not actor.asset_id else actor
            for actor in story.characters
        ]})
        if not old and (result.get("portrait_evidence", {}).get(source_id) or {}).get("clarification"):
            if any(actor.asset_id == source_id and actor.name != source["name"] for actor in story.characters):
                raise ArtifactError(f"{source_id} 的已采用姓名是 {source['name']}，请用此姓名保存剧本。")
        # “沿用角色写剧本”约束首次交稿；后续用户仍可改名、换角或移除角色。
        if not old and all(actor.asset_id != source_id for actor in story.characters):
            raise ArtifactError(f"请在沿用该角色的人物小传中填写 asset_id={source_id}。")
    bindings = [actor.asset_id for actor in story.characters if actor.asset_id]
    if len(set(bindings)) != len(bindings) or any(assets.get(key, {}).get("kind") != "character" for key in bindings):
        raise ArtifactError("每张角色图只能关联本集一个人物，asset_id 必须指向本章已保存的角色。")
    _validate_sources(story, records=records)
    lines = {line.dialogue_id: line.model_dump() for line in story.dialogues}
    if not allow_source_rewrite:
        for line in old.get("dialogues", []):
            if line.get("locked") and lines.get(line["dialogue_id"]) != line:
                raise ArtifactError(f"locked source dialogue {line['dialogue_id']} cannot be removed or rewritten")
    if emotion_points is not None:
        curve = StoryEmotionCurve(story_version=version, points=emotion_points)
        # 相同 event_id 可以跨越多个动作；用“场次 + 场内第几个节拍”校验落点和先后顺序。
        positions = {(scene.scene_id, n): (index, n) for index, scene in enumerate(story.scenes)
                     for n in range(1, len(scene.beats) + 1)}
        anchors = [(point.scene_id, point.beat_number) for point in curve.points]
        if any(anchor not in positions for anchor in anchors):
            raise ArtifactError("情绪曲线必须引用本版剧本已有的 scene_id 和场内节拍序号（从 1 开始）。")
        if any(positions[left] >= positions[right] for left, right in pairwise(anchors)):
            raise ArtifactError("情绪曲线的点位须按分场和节拍先后排列，每个节拍只能标记一次。")
        # 曲线供用户审阅，单独归档可保持历史剧本摘要与媒体封版协议稳定。
        result["story_emotion_curve"] = curve.model_dump()
    elif "story_emotion_curve" in result:
        # LangGraph 按键合并状态，显式清空才能让已出现过的旧版本曲线生效期结束。
        result["story_emotion_curve"] = None
    result["story_spec"] = {**story.model_dump(), "version": version}
    current = {scene.scene_id for scene in story.scenes}
    result["director_storyboard"] = {key: scene for key, scene in result.get("director_storyboard", {}).items() if key in current}
    return result


def _validate_scene(scene, director):
    """按剧本节拍覆盖原动作与对白；跨镜声音只引用前镜在说的那一句。"""
    beat_events = [key for beat in scene.beats for key in beat.event_ids]
    beat_lines = [key for beat in scene.beats for key in beat.dialogue_ids]
    shot_events = [key for shot in director.shots for key in shot.event_ids]
    if list(dict.fromkeys(shot_events)) != list(dict.fromkeys(beat_events)):
        raise ArtifactError(f"{scene.scene_id}: shots must cover the scene events in story order")
    if [key for shot in director.shots for key in shot.dialogue_ids] != beat_lines:
        raise ArtifactError(f"{scene.scene_id}: start each scene dialogue once, in story order")
    prior_lines = set()
    for shot in director.shots:
        if shot.on_screen_cast is not None:
            visible = {name for block in shot.on_screen_cast for name in block.characters}
            unknown = visible.difference(scene.characters)
            if unknown:
                raise ArtifactError(f"{shot.shot_id}: on_screen_cast contains unknown scene characters: {sorted(unknown)}")
        continued = set(shot.continued_dialogue_ids)
        if len(continued) != len(shot.continued_dialogue_ids) or not continued <= prior_lines:
            raise ArtifactError(f"{shot.shot_id}: continued dialogue must be audible in the preceding shot")
        prior_lines = continued.union(shot.dialogue_ids)


def save_director_scene(artifacts, payload, expected_version=0):
    result = _copy(artifacts)
    story = EpisodeStory.model_validate(result.get("story_spec"))
    director = DirectorScene.model_validate(payload)
    scene = next((scene for scene in story.scenes if scene.scene_id == director.scene_id), None)
    if scene is None:
        raise ArtifactError("unknown director scene_id; read the saved episode scenes")
    catalog = result.setdefault("director_storyboard", {})
    version = _next_version(catalog.get(scene.scene_id), expected_version)
    _validate_scene(scene, director)
    ids = [shot.shot_id for shot in director.shots]
    used = {shot["shot_id"] for key, entry in catalog.items() if key != scene.scene_id for shot in entry["shots"]}
    if len(set(ids)) != len(ids) or used.intersection(ids):
        raise ArtifactError("shot_id must be unique across this episode; keep unchanged shot IDs stable")
    catalog[scene.scene_id] = {**director.model_dump(), "version": version}
    return result


def _ordered_shots(artifacts):
    """用剧本场序还原镜头顺序，避免工具先后保存的顺序影响成片。"""
    story = EpisodeStory.model_validate(artifacts.get("story_spec"))
    directors = artifacts.get("director_storyboard") or {}
    if set(directors) != {scene.scene_id for scene in story.scenes}:
        raise ArtifactError("finish every episode scene's director storyboard before grouping")
    shots = {}
    for scene in story.scenes:
        director = DirectorScene.model_validate(directors[scene.scene_id])
        if director.scene_id != scene.scene_id:
            raise ArtifactError("director scene key mismatch")
        _validate_scene(scene, director)
        for shot in director.shots:
            if shot.shot_id in shots:
                raise ArtifactError("shot_id must be unique across the episode")
            shots[shot.shot_id] = (scene.scene_id, shot)
    return story, shots


def _validate_groups(groups, shots, *, allowed_seconds=None, rounded=False):
    grouped = [key for group in groups for key in group.shot_ids]
    if grouped != list(shots):
        raise ArtifactError("video groups must cover each adjacent director shot once, in scene order")
    previous = None
    for index, group in enumerate(groups, 1):
        if allowed_seconds is not None and group.request_seconds not in allowed_seconds:
            raise ArtifactError(f"{group.segment_id}: 当前视频通道可用的段长（秒）：{allowed_seconds}")
        if group.segment_id != f"segment_{index}":
            raise ArtifactError("order groups as segment_1..N; director shot IDs remain stable")
        estimates = sum(Decimal(str(shots[key][1].estimated_seconds)) for key in group.shot_ids)
        if rounded:
            if estimates > 15 or round_seconds(estimates) > group.request_seconds:
                raise ArtifactError(f"{group.segment_id}: rounded performance exceeds request_seconds "
                                    "or the 15-second limit")
        elif estimates > group.request_seconds + Decimal("0.001"):
            raise ArtifactError(f"{group.segment_id}: estimated performance exceeds request_seconds")
        first_scene, first_shot = shots[group.shot_ids[0]]
        if first_shot.continued_dialogue_ids:
            raise ArtifactError(f"{group.segment_id}: a video boundary would split spoken dialogue")
        if group.transition == "continue":
            if (not previous or first_scene != shots[previous.shot_ids[-1]][0]
                    or group.entry_state.split() != previous.exit_state.split()):
                raise ArtifactError("continue requires the previous group's scene and exact exit state")
        elif not group.transition_reason.strip():
            raise ArtifactError("cut requires a transition_reason, including the opening")
        ref_ids = [reference.resource_id for reference in group.references]
        if len(ref_ids) != len(set(ref_ids)):
            raise ArtifactError(f"{group.segment_id}: duplicate reference resource_id")
        previous = group


def save_video_groups(artifacts, payload, expected_version=0, *, max_clips=MAX_CONCAT_CLIPS, provider=None,
                      rounded=False):
    result = _copy(artifacts)
    version = _next_version(result.get("video_groups"), expected_version)
    groups = VideoGroups.model_validate(payload)
    # 在新建或修改分组时给导演反馈；历史产物仍可读取，无须改写已审分镜。
    if len(groups.groups) > max_clips:
        raise ArtifactError(f"本集最多支持 {max_clips} 个视频段，当前为 {len(groups.groups)} 段。"
                            "请合并可连续表演的分镜，保留完整对白；超出时长时请用户拆集。")
    _, shots = _ordered_shots(result)
    _validate_groups(groups.groups, shots, allowed_seconds=allowed_segment_seconds(provider), rounded=rounded)
    result["video_groups"] = {**groups.model_dump(), "version": version}
    current = {group.segment_id for group in groups.groups}
    for name in ("video_plan", "image_bindings"):
        if name in result:
            result[name] = {key: value for key, value in (result[name] or {}).items() if key in current}
    return result


def _direction(story, shots, group):
    """只纳入本组拍摄所需的镜头和事实；导演批注等全章展示信息不会改变请求。"""
    directed = [shots[key] for key in group.shot_ids]
    event_ids = {key for _, shot in directed for key in shot.event_ids}
    line_ids = {key for _, shot in directed for key in shot.dialogue_ids}
    scenes = {scene_id for scene_id, _ in directed}
    return content_digest({
        "group": group.model_dump(), "shots": [shot.model_dump() for _, shot in directed],
        "events": [event.model_dump() for event in story.events if event.event_id in event_ids],
        "dialogues": [line.model_dump() for line in story.dialogues if line.dialogue_id in line_ids],
        "scenes": [{"scene_id": scene.scene_id, "setting": scene.setting, "blocking": scene.blocking,
                    "beats": [beat.model_dump() for beat in scene.beats if event_ids.intersection(beat.event_ids)
                              or line_ids.intersection(beat.dialogue_ids)]}
                   for scene in story.scenes if scene.scene_id in scenes],
        "visual_style": story.visual_style,
    })


def image_seal(artifacts, *, production=None, max_clips=None, min_references=None, max_references=None):
    """预览封版不要求已有视频正文；分组及预计花费约束在生图授权前核对。"""
    story, shots = _ordered_shots(artifacts)
    groups = VideoGroups.model_validate(artifacts.get("video_groups")).groups
    options = production or {}
    allowed = allowed_segment_seconds((options.get("video") or {}).get("provider")) if production is not None else None
    _validate_groups(groups, shots, allowed_seconds=allowed)
    total = sum(group.request_seconds for group in groups)
    if options.get("total_duration_seconds") not in (None, total):
        raise ArtifactError("video group durations must sum to the requested episode total_duration_seconds")
    fixed = options.get("generated_segment_duration_seconds")
    if fixed is not None and any(group.request_seconds != fixed for group in groups):
        raise ArtifactError("video group duration must match the requested fixed segment duration")
    if max_clips is not None and options.get("stop_after") == "video_concat" and len(groups) > max_clips:
        raise ArtifactError(f"episode exceeds the maximum {max_clips} generated clips")
    assets = artifacts.get("asset_specs") or {}
    versions = {}
    for group in groups:
        count = len(group.references)
        if ((min_references is not None and count < min_references)
                or (max_references is not None and count > max_references)):
            raise ArtifactError(f"{group.segment_id}: reference count outside selected provider limits")
        for ref in group.references:
            key = ref.resource_id
            if key not in assets or AssetSpec.model_validate(assets[key]).asset_id != key:
                raise ArtifactError(f"{group.segment_id}: save the required asset {key} before preview review")
            versions[key] = content_digest(assets[key])
    seal = {
        "schema_version": 3, "story_digest": content_digest(story.model_dump()),
        "total_duration_seconds": total, "asset_digests": versions,
        "segment_ids": [group.segment_id for group in groups],
        "segment_digests": {group.segment_id: _direction(story, shots, group) for group in groups},
    }
    return {**seal, "digest": content_digest(seal)}


def require_image_seal(artifacts):
    seal = artifacts.get("image_seal")
    if not seal or seal != image_seal(artifacts):
        raise ArtifactError("image_seal_missing_or_stale: submit the current director preview and asset plan for review")
    return seal


def freeze_image_bindings(artifacts):
    """用实际归档图片创建稳定的段内槽位，检查内容版本，拒绝签名 URL 或缺图。"""
    seal = require_image_seal(artifacts)
    images = (artifacts.get("render_manifest") or {}).get("images", {})
    result = {}
    for group in artifacts["video_groups"]["groups"]:
        bindings = []
        for slot, ref in enumerate(group["references"], 1):
            rid = ref["resource_id"]
            entry = images.get(rid) or {}
            image = entry.get("image") or {}
            uri = urlsplit(image.get("s3_url") or "")
            archived = uri.scheme == "s3" and uri.netloc and uri.path.strip("/") and not (uri.query or uri.fragment)
            if (image.get("resource_id") != rid or entry.get("spec_digest") != seal["asset_digests"][rid]
                    or not (archived or is_cdn_upload(image))):
                raise ArtifactError(f"{rid}: current verified image is not available")
            bindings.append(ImageBinding.model_validate({
                **ref, "slot": slot, "asset_id": image.get("asset_id"), "content_sha256": image.get("content_sha256"),
                "s3_url": image["s3_url"],
            }).model_dump())
        sid = group["segment_id"]
        result[sid] = {"segment_id": sid, "bindings_revision": content_digest({"segment_id": sid, "bindings": bindings}),
                       "bindings": bindings}
    return result


def _group(artifacts, sid):
    for group in (artifacts.get("video_groups") or {}).get("groups", []):
        if group["segment_id"] == sid:
            return group
    raise ArtifactError(f"unknown video group {sid}")


def project_segment(artifacts, sid):
    """映射已审镜号、逐字对白和局部时间。最终提示词字节保持 Manager 保存的内容。"""
    plan = (artifacts.get("video_plan") or {}).get(sid)
    if not plan:
        raise ArtifactError(f"{sid}: save a final video plan first")
    group = _group(artifacts, sid)
    directions = {shot["shot_id"]: shot for scene in artifacts["director_storyboard"].values() for shot in scene["shots"]}
    lines = {line["dialogue_id"]: line for line in artifacts["story_spec"]["dialogues"]}
    ids, endpoints = group["shot_ids"], plan["shot_end_seconds"]
    if (len(ids) != len(endpoints) or endpoints[-1] != group["request_seconds"]
            or any(end <= start for start, end in pairwise([0, *endpoints]))):
        raise ArtifactError("shot_end_seconds must rise in shot order and end at the group's request_seconds")
    shots = []
    for key, (start, end) in zip(ids, pairwise([0, *endpoints]), strict=True):
        shot = directions[key]
        spoken = [{"source_dialogue_id": k, "speaker": lines[k]["speaker"], "text": lines[k]["text"]}
                  for k in shot["dialogue_ids"]]
        shots.append({"shot_id": key, "start_seconds": start, "end_seconds": end, "action": shot["action"],
                      "camera": shot["camera"], "source_event_ids": shot["event_ids"], "dialogue": spoken})
    return {
        "segment_id": sid, "index": int(sid.split("_")[1]), "duration_seconds": group["request_seconds"],
        "entry_state": group["entry_state"], "exit_state": group["exit_state"], "transition": group["transition"],
        "transition_reason": group["transition_reason"], "shots": shots,
        "asset_ids": [ref["resource_id"] for ref in group["references"]],
        "source_event_ids": list(dict.fromkeys(key for shot in shots for key in shot["source_event_ids"])),
        "video_prompt": plan["video_prompt"], "video_prompt_format": "manager_final",
    }


def save_video_plan(artifacts, payload, expected_version=0, *, production, audio):
    result = _copy(artifacts)
    data = VideoPlanInput.model_validate(payload)
    sid = data.segment_id
    frozen = (result.get("image_bindings") or {}).get(sid)
    live = freeze_image_bindings(result).get(sid)
    if not frozen or frozen != live or data.bindings_revision != frozen["bindings_revision"]:
        raise ArtifactError(f"{sid}: image bindings missing or stale; read current image_bindings")
    plans = result.setdefault("video_plan", {})
    version = _next_version(plans.get(sid), expected_version)
    plans[sid] = {**data.model_dump(), "version": version, "bindings": frozen["bindings"],
                  "direction_digest": result["image_seal"]["segment_digests"][sid]}
    projection = project_segment(result, sid)
    try:
        validate_final_prompt(projection, production, audio=audio)
        if projection["transition"] == "continue":
            validate_opening_blocking(data.video_prompt, projection["entry_state"])
    except ValueError as exc:
        raise ArtifactError(str(exc)) from exc
    return result


def episode_segment_digest(artifacts, sid):
    """用于修订时找出受影响的段；未完成／已删除的依赖由调用方按待制作处理。"""
    story = EpisodeStory.model_validate(artifacts.get("story_spec"))
    groups = VideoGroups.model_validate(artifacts.get("video_groups")).groups
    group = next((item for item in groups if item.segment_id == sid), None)
    if group is None:
        raise ArtifactError(f"{sid}: missing video group")
    scopes = set(group.shot_ids)
    shots = {}
    for entry in (artifacts.get("director_storyboard") or {}).values():
        scene = DirectorScene.model_validate(entry)
        for shot in scene.shots:
            if shot.shot_id in scopes:
                shots[shot.shot_id] = (scene.scene_id, shot)
    if any(key not in shots for key in group.shot_ids):
        raise ArtifactError(f"{sid}: missing director shots")
    direction = _direction(story, shots, group)
    index = groups.index(group)
    if group.transition == "continue" and (not index or groups[index - 1].exit_state.split() != group.entry_state.split()):
        raise ArtifactError(f"{sid}: previous exit_state changed under this continuous segment")
    return content_digest({"direction": direction, "plan": (artifacts.get("video_plan") or {}).get(sid),
                           "bindings": (artifacts.get("image_bindings") or {}).get(sid)})


def video_seal(artifacts):
    """复核每段实际图版本和已审导演意图，另存视频封版，图片授权仍可独立复用。"""
    bindings = freeze_image_bindings(artifacts)
    image = artifacts["image_seal"]
    plans = artifacts.get("video_plan") or {}
    if set(plans) != set(bindings) or artifacts.get("image_bindings") != bindings:
        raise ArtifactError("video_seal_incomplete: finalize every group against the current image bindings")
    digests = {}
    for sid, group in bindings.items():
        plan = plans[sid]
        if (plan["segment_id"] != sid or plan["bindings_revision"] != group["bindings_revision"]
                or plan["bindings"] != group["bindings"] or plan["direction_digest"] != image["segment_digests"][sid]):
            raise ArtifactError(f"{sid}: rewrite the stale video plan from current direction and image bindings")
        digests[sid] = content_digest({"direction": plan["direction_digest"], "plan": plan, "bindings": group})
    seal = {**image, "image_seal_digest": image["digest"], "segment_digests": digests}
    del seal["digest"]
    return {**seal, "digest": content_digest(seal)}


def require_video_seal(artifacts):
    seal = artifacts.get("video_seal")
    if not seal or seal != video_seal(artifacts):
        raise ArtifactError("video_seal_missing_or_stale: review the current video prompts and images")
    return seal
