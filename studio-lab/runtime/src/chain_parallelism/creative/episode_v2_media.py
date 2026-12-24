"""Versioned episode images, opening frames and Ref2V jobs on the existing media workers."""

from __future__ import annotations

import asyncio
from copy import deepcopy

from chain_parallelism.api_services.schemas import DEFAULT_BYTE_IMAGE_MODEL
from chain_parallelism.api_services.video import callback_payload
from chain_parallelism.api_services.video_routes import VideoCatalog
from chain_parallelism.creative.dialog_media import editable_segments
from chain_parallelism.creative.episode_contracts import VideoGroup
from chain_parallelism.creative.episode_image_revision import (
    bound_pixel_revision,
    image_pixel_revision,
)
from chain_parallelism.creative.episode_layouts import (
    layout_id_for_scene,
    layout_ids,
    same_location,
)
from chain_parallelism.creative.episode_v2_authoring import pair_direction, video_asset_references
from chain_parallelism.creative.image_prompt import IMAGE_LAYOUTS, IMAGE_RATIOS, scene_layout_prompt
from chain_parallelism.creative.production import _runtime, _verify_image
from chain_parallelism.execution import UnitFailed
from chain_parallelism.llm_gateway.structured import emit_event
from chain_parallelism.media_worker.identity import digest
from chain_parallelism.media_worker.nodes import generate_image
from chain_parallelism.media_worker.schema import MediaPrompt
from chain_parallelism.media_worker.uploads import uploaded_resource
from chain_parallelism.orchestration.review_contract import SegmentEdit, approved_edits
from chain_parallelism.reference_images import ReferenceImage, validate_task_references
from chain_parallelism.subtitles.policy import asr_subtitles_enabled
from chain_parallelism.subtitles.service import deliver_subtitled_video
from chain_parallelism.tasks.recording import recorded_node
from chain_parallelism.video_concat.client import legacy_delivery_limit_ms
from chain_parallelism.video_worker.contracts import VideoSegment
from chain_parallelism.video_worker.nodes import generate_video

DIRECT = "veyra-pro-direct"
FRAME_MODEL = "seedream 5.5"
IMAGE_KEYS = {"layout_images": "layout_images", "asset_images": "variant_images", "first_frames": "first_frames"}
ROUNDS = {"layout_images": "layouts", "asset_images": "images", "first_frames": "frames", "videos": "videos"}


def _ids(state, phase):
    a = state["artifacts"]
    if phase == "layout_images":
        return list(a.get("layout_specs") or {})
    if phase == "asset_images":
        variants = a.get("asset_variants") or {}
        selected = a.get("selected_variant_ids") or []
        if set(selected) - variants.keys() or set(variants) - (a.get("asset_specs") or {}).keys():
            raise ValueError("素材变体指向未知资源")
        return [rid for rid, v in variants.items() if v["required"] or rid in selected]
    return [g["segment_id"] for g in (a.get("video_groups") or {}).get("groups", [])]


def _targets(state, phase, targets):
    keys = _ids(state, phase)
    if targets is None:
        return keys
    if isinstance(targets, str) or not targets or set(targets) - set(keys):
        raise ValueError("本轮选项包含无效或未选择的素材或生成段")
    return [k for k in keys if k in targets]


def _source(row, revision=None):
    image = row["image"]
    return {"resource_id": image["resource_id"], "asset_id": image["asset_id"],
            "revision": revision or image_pixel_revision(row), "s3_url": image["s3_url"], "content_sha256": image["content_sha256"]}


def _round(state, phase, key):
    number = ((state["artifacts"].get("dialog_regenerations") or {}).get(ROUNDS[phase]) or {}).get(key, 0)
    if type(number) is not int or number < 0:
        raise ValueError("无效的媒体重做次数")
    return number


def _current(state, phase, key, *, approved=False):
    a = state["artifacts"]
    row = (a.get(IMAGE_KEYS[phase]) or {}).get(key)
    # During manifest pruning only, compare existing dependants to a still-displayed
    # prior portrait after its replacement failed. Actual new jobs must match current inputs.
    retained = (state.get("_retained_portraits") or {}).get(key) if phase == "asset_images" else None
    if not row or row.get("revision") != (retained or _image_job(state, phase, key)[1]):
        raise ValueError(f"{key} 缺少当前版本的图像")
    if approved:
        approval = "approved_layouts" if phase == "layout_images" else "approved_frames"
        if (a.get(approval) or {}).get(key) != row["revision"]:
            raise ValueError(f"{key} 当前图像尚未确认")
    return row


def _variant_base(a, key):
    meta = a["asset_variants"][key]
    subject = meta["subject_id"]
    if subject == key or a["asset_specs"][key]["kind"] == "location":
        return None
    base = a["asset_variants"].get(subject)
    if not base or base["subject_id"] != subject or a["asset_specs"][subject]["kind"] != a["asset_specs"][key]["kind"]:
        raise ValueError("变体必须引用同类素材的稳定主体")
    # An optional, unselected base should never trigger an extra paid image.
    return subject if base["required"] or subject in (a.get("selected_variant_ids") or []) else None


def _edit_sources_and_prompt(operation, sources, artifacts, layout_source, portrait_source=None):
    base = operation["base"]
    ordered = [base]
    labels = ["Image 1 is the image to edit. Preserve the unrequested parts of this image."]
    seen = {base["s3_url"]}
    for source in sources:
        if source["s3_url"] in seen:
            continue
        seen.add(source["s3_url"])
        ordered.append(source)
        slot = len(ordered)
        rid = source["resource_id"]
        if rid == layout_source:
            role = "floor plan for spatial relationships only; retain real surface textures where the drawing has annotations"
        elif rid == portrait_source:
            role = "reference photograph of the original person for facial likeness and unchanged outfit details"
        else:
            spec = (artifacts.get("asset_specs") or {}).get(rid) or {}
            role = f'{spec.get("kind", "character")} reference: {spec.get("name") or rid}'
        labels.append(f"Image {slot} is a {role}.")
    return ordered, "\n".join(labels) + "\n\n" + operation["instruction"]


def _image_job(state, phase, key):
    a = state["artifacts"]
    p = state["request"]["production"]
    ratio = p.get("aspect_ratio") or "16:9"
    model = p.get("image_model", DEFAULT_BYTE_IMAGE_MODEL)
    sources, details = [], {}
    original = None
    operation = None
    layout_source = None
    upload_source = None
    evidence = None
    if phase == "layout_images":
        rid = "layout_" + digest(key)[:20]
        spec = a["layout_specs"][key]
        prompt = spec["image_prompt"]
        # Keep historical scene-keyed inputs identical for archived images and pending requests.
        details["layout_id" if "layout_id" in spec else "scene_id"] = key
    elif phase == "asset_images":
        rid = key
        spec = a["asset_specs"][key]
        v = a["asset_variants"][key]
        operation = v.get("image_revision")
        details = {k: v[k] for k in ("subject_id", "variant_id", "scene_id") if v.get(k)}
        if v.get("portrait_version_id"):
            details["portrait_version_id"] = v["portrait_version_id"]
        ratio = IMAGE_RATIOS[spec["kind"]]
        prompt = spec["image_prompt"]
        if spec["kind"] == "location":
            layout_id = layout_id_for_scene(a, v["scene_id"])
            if layout_id is not None:
                sources.append(_source(_current(state, "layout_images", layout_id, approved=True)))
                layout_source = sources[0]["resource_id"]
                prompt = scene_layout_prompt(prompt, v.get("layout_prompt_version"))
        elif base := _variant_base(a, key):
            base_row = _current(state, "asset_images", base)
            previous = (a.get("variant_images") or {}).get(key) or {}
            frozen = next((s["revision"] for s in previous.get("source_revisions", []) if s["resource_id"] == base), None)
            sources.append(_source(base_row, bound_pixel_revision(a, base, frozen)))
        if spec.get("reference_id"):
            uploads = state["request"].get("reference_images") or []
            ref = next((ReferenceImage.model_validate(r) for r in uploads if r["reference_id"] == spec["reference_id"]), None)
            if ref is None:
                raise ValueError("素材的上传参考图不存在")
            if spec["kind"] != "character" or ref.category != "character":
                raise ValueError("只有人物素材可以绑定上传的人物参考图")
            upload_source = ref.reference_id
            evidence = (a.get("portrait_evidence") or {}).get(key)
            if evidence:
                if (evidence["reference_id"] != ref.reference_id
                        or evidence["portrait_version_id"] != v.get("portrait_version_id")):
                    raise ValueError(f"{key} 的造型描述与本版人物原图不一致")
                details["portrait_evidence"] = deepcopy(evidence)
            elif not operation and v["subject_id"] == key and v["variant_id"] in {"default", "base"}:
                # Already-made costume sheets and historical uploads keep their frozen receipts.
                original = ref
                prompt = "用户上传原图"
            if ref.s3_uri not in {source["s3_url"] for source in sources}:
                sources.append({"resource_id": ref.reference_id, "asset_id": ref.reference_id,
                                "revision": ref.content_hash, "s3_url": ref.s3_uri, "content_sha256": ref.content_hash})
    elif phase == "first_frames":
        pair = a["prompt_pairs"][key]
        operation = pair.get("image_revision")
        scene = pair["scene_id"]
        layout_id = layout_id_for_scene(a, scene)
        if pair.get("layout_id", scene) != layout_id:
            raise ValueError(f"{key} 摄影方案的地点已更换")
        layout_revision = None
        if layout_id is not None:
            layout = _current(state, "layout_images", layout_id, approved=True)
            layout_revision = layout["revision"]
            sources.append(_source(layout))
            layout_source = sources[0]["resource_id"]
        if "layout_revision" in pair and pair["layout_revision"] != layout_revision:
            raise ValueError(f"{key} 摄影方案的平面图版本已更换")
        allowed = set(_ids(state, "asset_images"))
        refs = pair["reference_ids"]
        if len(refs) != len(set(refs)) or set(refs) - allowed:
            raise ValueError(f"{key} 首帧引用未选择或重复的变体")
        asset_revisions = {}
        for ref in refs:
            v = a["asset_variants"][ref]
            if a["asset_specs"][ref]["kind"] == "location" and not same_location(a, v.get("scene_id"), scene):
                raise ValueError(f"{key} 使用了其他场景的场景图")
            row = _current(state, "asset_images", ref)
            frozen = (pair.get("reference_revisions") or {}).get(ref)
            source = _source(row, bound_pixel_revision(a, ref, frozen))
            sources.append(source)
            asset_revisions[ref] = source["revision"]
        if "reference_revisions" in pair and pair["reference_revisions"] != asset_revisions:
            raise ValueError(f"{key} 摄影方案引用的素材变体版本已更换")
        rid = key.replace("segment_", "frame_", 1)
        edit_base = (a.get("opening_edit_bases") or {}).get(key)
        if edit_base and not operation:
            old_frame = _source(edit_base)
            if old_frame["resource_id"] != rid or edit_base.get("segment_id") != key:
                raise ValueError("首帧局部修订必须引用本段的原首帧")
            sources.append(old_frame)
        prompt, model = pair["image_prompt"], FRAME_MODEL
        details = {"segment_id": key, "scene_id": scene}
        if parent := pair.get("review_parent_revision"):
            details["review_parent_revision"] = parent
    else:
        raise ValueError("未知单集图片阶段")
    if operation:
        base = operation["base"]
        if base["resource_id"] != rid:
            raise ValueError("图片操作必须绑定本对象的实际图片")
        details.update(image_revision_mode=operation["mode"], base_revision=base["revision"])
        if operation["mode"] == "edit":
            sources, prompt = _edit_sources_and_prompt(operation, sources, a, layout_source,
                                                      upload_source if evidence else None)
            if phase == "first_frames" and pair.get("review_parent_revision"):
                prompt += "\n\nTarget opening frame:\n" + pair["image_prompt"]
        elif operation["mode"] == "regenerate":
            # A formally bound uploaded portrait remains the identity reference even when the shown
            # first version was adopted directly from that upload.
            sources = [s for s in sources if s["s3_url"] != base["s3_url"] or s["resource_id"] == upload_source]
        else:
            raise ValueError("未知图片修改方式")
    if evidence:
        photo = next(i for i, source in enumerate(sources, 1) if source["s3_url"] == ref.s3_uri)
        parts = [f"Make a 16:9 character reference sheet. Use Image {photo} for the person's likeness. "
                 "Preserve their facial features, hairstyle and outfit except for the user's specified changes. "
                 "Remove background objects, lettering and furniture. " + IMAGE_LAYOUTS["character"],
                 "Visible in the source photograph: " + evidence["visible_features"]]
        if prompt:
            parts.append(prompt)
        if evidence["user_styling"]:
            parts.append("User-specified styling for this version (overrides source appearance): " + evidence["user_styling"])
        prompt = "\n\n".join(parts)
    urls = [s["s3_url"] for s in sources]
    job = MediaPrompt(resource_id=rid, prompt=prompt, aspect_ratio=ratio, image_model=model,
                      reference_images=urls, reference_image_hashes={s["s3_url"]: s["content_sha256"] for s in sources})
    if original:
        job.reference_source = original
        revision = digest({"uploaded": sources, "variant": details, "resource_id": rid})
    else:
        revision = digest({"job": job.model_dump(), "sources": sources, "round": _round(state, phase, key),
                           "variant": details})
    job.asset_id = "image_" + revision[:20]
    return job, revision, {"source_revisions": sources, **details}


def rebind_portrait_image(state, key):
    """Freeze corrected text with the existing pixels; both receipts remain reproducible."""
    art = state["artifacts"]
    previous = art["variant_images"][key]
    evidence = art["portrait_evidence"][key]
    if (not previous.get("portrait_evidence") or
            previous["portrait_evidence"]["portrait_version_id"] != evidence["portrait_version_id"]):
        raise ValueError(f"{key} 当前图片没有对应的原始定妆版本")
    _, revision, details = _image_job(state, "asset_images", key)
    if revision == previous["revision"]:
        return
    row = {**previous, "portrait_evidence": details["portrait_evidence"], "revision": revision,
           "pixels_from_revision": image_pixel_revision(previous)}
    versions = art.get("image_versions") or {}
    history = {**versions.get(key, {}), previous["revision"]: previous, revision: row}
    update = {"artifacts": {
        "image_versions": {**versions, key: history},
        "variant_images": {**art["variant_images"], key: row},
        "render_manifest": deepcopy(art.get("render_manifest") or {}),
    }}
    _prune(state, update)
    art.update(update["artifacts"])


def _video_job(state, group):
    a = state["artifacts"]
    p = state["request"]["production"]
    sid = group["segment_id"]
    pair = a["prompt_pairs"][sid]
    if "direction_digest" in pair:
        shot_group = VideoGroup.model_validate(group)
        scene_shots = (a.get("director_storyboard", {}).get(pair["scene_id"]) or {}).get("shots", [])
        if (not any(shot["shot_id"] == shot_group.shot_ids[0] for shot in scene_shots)
                or pair_direction(a, shot_group) != pair["direction_digest"]):
            raise ValueError(f"{sid} 的导演分镜或场次已更换，请重新确认本段摄影方案。")
    frame = _current(state, "first_frames", sid, approved=True)
    refs = [_source(frame)]
    layout_id = layout_id_for_scene(a, pair["scene_id"])
    if layout_id is not None:
        refs.append(_source(_current(state, "layout_images", layout_id, approved=True)))
    # Previously approved pairs have two-image prompts and may already have a paid job in the journal.
    if "video_references" in pair:
        bindings = video_asset_references(a, group, pair["scene_id"], pair["reference_ids"],
                                          frozen=pair["video_references"])
        if bindings != pair["video_references"]:
            raise ValueError(f"{sid} 视频引用的资产或版本已更换，请重新确认成对提示词。")
        for binding in bindings:
            rid = binding["resource_id"]
            refs.append(_source(_current(state, "asset_images", rid), binding["revision"]))
    call = VideoCatalog.get(DIRECT)
    options = p.get("video") or {}
    call.params.censoring_level = options.get("censoring_level")
    call.params.prompt = pair["video_prompt"]
    call.params.ratio = options.get("ratio") or p.get("aspect_ratio") or "16:9"
    call.params.audio = options.get("audio") if options.get("audio") is not None else p.get("audio_enabled", True)
    if options.get("resolution"):
        call.params.resolution = options["resolution"]
    call.params.duration = group["request_seconds"]
    call.params.media = [{"type": "reference_image", "url": item["s3_url"]} for item in refs]
    callback_payload(call, check_urls=False)
    segment = VideoSegment(segment_id=sid, shot_ids=group["shot_ids"], scene_ids=[pair["scene_id"]],
                           duration=call.params.duration, resource_ids=[s["resource_id"] for s in refs],
                           prompt=call.params.prompt, video_request=call.params, issues=[])
    revision = digest({"provider": DIRECT, "request": segment.model_dump(), "references": refs,
                       "language": state["request"].get("output_language", "zh-Hans"), "round": _round(state, "videos", sid)})
    return segment, revision, refs


def _plot(jobs):
    return {"story_id": "episode_v2", "provider": DIRECT, "create_path": VideoCatalog.get(DIRECT).paths.create,
            "duration_seconds": sum(s.duration for s, _, _ in jobs), "request_ready": True,
            "segments": [s.model_dump() for s, _, _ in jobs]}


def _prune(state, update):
    """Drop only stale active projections. Successful and pending jobs retain their immutable journals."""
    delta = update["artifacts"]
    a = {**state["artifacts"], **delta}
    retained = {}
    working = {**state, "artifacts": a, "_retained_portraits": retained}
    manifest = delta["render_manifest"]
    for phase, name in IMAGE_KEYS.items():
        rows = a.get(name) or {}
        if not rows:
            continue
        live = {}
        keys = set(_ids(working, phase))
        for key, row in rows.items():
            try:
                if key not in keys:
                    continue
                if _image_job(working, phase, key)[1] == row["revision"]:
                    live[key] = row
                elif phase == "asset_images" and row.get("portrait_evidence"):
                    live[key] = row
                    retained[key] = row["revision"]
            except (ValueError, KeyError):
                continue
        if live != rows:
            a[name] = delta[name] = live
    current_groups = (a.get("video_groups") or {}).get("groups") or []
    rows = manifest.get("segments") or {}
    live = {}
    for group in current_groups:
        sid = group["segment_id"]
        if sid in rows:
            try:
                if _video_job(working, group)[1] == rows[sid]["input_digest"]:
                    live[sid] = rows[sid]
            except (KeyError, ValueError):
                continue
    if live != rows:
        manifest["segments"] = live
        videos = [row["result"] for row in live.values()]
        delta["video_worker"] = {"videos": videos, "total": len(current_groups),
                                 "completed": sum(v["status"] == "succeeded" for v in videos), "provider": DIRECT}
        delta.update(video_concat=None, subtitles=None, plot=None)
        manifest["concat"] = None
    images = {r["image"]["resource_id"]: r for k in IMAGE_KEYS.values() for r in (a.get(k) or {}).values()}
    manifest.update(workflow="episode_v2", images={rid: {**r, "spec_digest": r["revision"]} for rid, r in images.items()},
                    asset_versions={rid: r["revision"] for rid, r in images.items()})
    delta["media_worker"] = {"resources": [r["image"] for r in images.values()], "errors": []}


def _worker_update(update, result):
    update.setdefault("stage_record_refs", {}).update(result.get("stage_record_refs") or {})
    update["artifacts"].update(result.get("artifacts") or {})


async def _publish(runtime, writer, config, name, value, stage):
    await runtime.context.reporter.put_artifact(name, value, stage=stage)
    emit_event(writer, config, {"type": "artifact", "step": name, "artifact": deepcopy(value)})


async def _generate_version(runtime, writer, config, job, revision, *, single_submission=False):
    action = recorded_node("generate", generate_image, record_stage="image_generation", record_unit=job.asset_id)
    options = {**config, "configurable": {**config.get("configurable", {}), "image_tool_retry": not single_submission,
                                          "ifc_image_recovery_seal": revision, "image_single_submission": single_submission}}
    return await action({"image_job": job.model_dump()}, _runtime(runtime), writer, options)


def _retain_image_failures(state, update, phase, missing):
    """局部恢复后，只带回本版仍缺且输入摘要完全相同的失败。"""
    working = {**state, "artifacts": {**state["artifacts"], **update["artifacts"]}}
    for target in missing:
        try:
            job, _, _ = _image_job(working, phase, target)
        except (ValueError, KeyError):
            # 未生成的依赖项还没有可确认的输入，不能借用旧版错误。
            continue
        key = "failure_" + job.asset_id
        previous = state["artifacts"].get(key)
        if previous and previous.get("resource_id") == job.resource_id:
            update["artifacts"].setdefault(key, previous)


async def _images(state, runtime, writer, config, phase, targets):
    a = state["artifacts"]
    key = IMAGE_KEYS[phase]
    deps = runtime.context
    uploads = [ReferenceImage.model_validate(r) for r in state["request"].get("reference_images") or []]
    validate_task_references(uploads, deps.task_id)
    jobs = {target: _image_job(state, phase, target) for target in _targets(state, phase, targets)}
    rows = {k: v for k, v in (a.get(key) or {}).items() if k in _ids(state, phase)}
    versions = deepcopy(a.get("image_versions") or {})
    manifest = deepcopy(a.get("render_manifest") or {})
    update = {"artifacts": {key: rows, "image_versions": versions, "render_manifest": manifest},
              "last_task": "media_worker", "last_status": "candidate"}
    adopted = {}
    for target, (job, _, _) in jobs.items():
        if ref := job.reference_source:
            image = uploaded_resource(ref.model_dump(), job.resource_id)
            await _verify_image(deps.reporter.store, deps.task_id, job.resource_id, image)
            adopted[target] = image

    async def run_one(target, job, revision, details):
        rid = job.resource_id
        previous = (versions.get(rid) or {}).get(revision) or rows.get(target) or {}
        if target in adopted:
            image = adopted[target]
            await deps.reporter.put_artifact(image["asset_id"], image, stage="media_worker")
            update["artifacts"]["image_" + image["asset_id"]] = image
        elif previous.get("revision") == revision:
            image = previous["image"]
        else:
            try:
                result = await _generate_version(runtime, writer, config, job, revision)
            except UnitFailed as exc:
                _worker_update(update, exc.output)
                raise
            _worker_update(update, result)
            image = result["artifacts"]["image_" + job.asset_id]
        if target not in adopted:
            await _verify_image(deps.reporter.store, deps.task_id, rid, image)
        if previous.get("revision") == revision and previous.get("pixels_from_revision"):
            row = previous
        else:
            row = {"revision": revision, "image": image, **details}
        versions.setdefault(rid, {})[revision] = row
        rows[target] = row

    # Discard pending replacements from the current view before work; historical receipts stay versioned.
    for target, (job, revision, _) in jobs.items():
        previous = rows.get(target)
        if previous and previous["revision"] != revision:
            versions.setdefault(job.resource_id, {})[previous["revision"]] = previous
            if phase != "asset_images" or not previous.get("portrait_evidence"):
                del rows[target]
    results = await asyncio.gather(*(run_one(k, *job) for k, job in jobs.items()), return_exceptions=True)
    error = next((v for v in results if isinstance(v, BaseException)), None)
    for (job, _, _), exc in zip(jobs.values(), results, strict=True):
        if isinstance(exc, asyncio.CancelledError):
            raise exc
        if isinstance(exc, Exception):
            # 校验或持久化异常有时发生在 worker 写入回执之外，不能因此丢失失败项。
            update["artifacts"].setdefault("failure_" + job.asset_id, {
                "resource_id": job.resource_id, "asset_id": job.asset_id,
                "error": type(exc).__name__, "error_type": type(exc).__name__, "submission_status": "unknown",
            })
    _prune(state, update)
    manifest["status"] = "partial" if error else "assets_ready"
    await _publish(runtime, writer, config, key, update["artifacts"][key], "media_worker")
    await _publish(runtime, writer, config, "render_manifest", manifest, "render")
    if error:
        missing = set(_ids(state, phase)) - jobs.keys() - update["artifacts"][key].keys()
        _retain_image_failures(state, update, phase, missing)
        update["last_status"] = "partial"
        raise UnitFailed(str(error), update) from error
    return update


async def _deliver(state, runtime, writer, config):
    a = state["artifacts"]
    dialog = state.get("dialog") or {}
    manifest = deepcopy(a["render_manifest"])
    rows = manifest["segments"]
    expected = _ids(state, "videos")
    selected = dialog.get("delivery_segments")
    selected = expected if selected is None else selected
    if not selected or selected != [k for k in expected if k in selected]:
        raise ValueError("交付片段必须按审定的生成段顺序选择")
    groups = {g["segment_id"]: g for g in a["video_groups"]["groups"]}
    sources = [s for s in editable_segments(a) if s["segment_id"] in selected]
    if [s["segment_id"] for s in sources] != selected:
        raise ValueError("交付清单包含尚未成功归档的生成段")
    for src in sources:
        _, revision, _ = _video_job(state, groups[src["segment_id"]])
        if revision != src["archive_revision"]:
            raise ValueError("分段视频已过期，请先重新确认当前版本")
    edits = dialog.get("delivery_edits")
    cuts = None
    if edits:
        edits = approved_edits(sources, [SegmentEdit.model_validate(e) for e in edits])
        by_id = {e["segment_id"]: e["remove"] for e in edits}
        cuts = [by_id.get(sid, []) for sid in selected]
    urls = [rows[sid]["result"]["s3_url"] for sid in selected]
    deps = runtime.context
    # Missing only on deliveries already approved by the earlier Runtime. Their journal and ASR use this digest.
    limit = dialog.get("delivery_max_duration_ms") or legacy_delivery_limit_ms(deps.task_id)
    revision = digest({"episode_sources": sources, "edits": edits, "max_duration_ms": limit})
    update = {"artifacts": {"render_manifest": manifest}, "last_task": "video_concat", "last_status": "candidate"}
    try:
        if asr_subtitles_enabled(state["request"]["production"]):
            delivery = await deliver_subtitled_video(task_id=deps.task_id, revision=revision, segment_ids=selected,
                urls=urls, runtime=runtime, writer=writer, config=config, edits=edits, cuts=cuts,
                episode_limit=True, max_duration_ms=limit)
            update["artifacts"]["subtitles"] = delivery
            update["stage_record_refs"] = delivery.get("stage_record_refs") or {}
            update["last_task"] = "subtitles.prepare"
            result = delivery["clean_video"]
        else:
            result = await deps.video_concat.client.render_episode(task_id=deps.task_id, urls=urls, revision=revision,
                edits=cuts, retry_failed=True, max_duration_ms=limit)
        if type(result.get("duration_ms")) is not int or not 0 < result["duration_ms"] <= limit:
            raise ValueError(f"单集实际成片时长必须大于零且不超过 {limit // 1000} 秒")
        result = {**result, "segment_ids": selected, "revision": revision, "input_digest": revision,
                  "duration_seconds": result["duration_ms"] / 1000, "status": "succeeded"}
        if edits:
            result["edits"] = edits
        if selected != expected:
            result["omitted_segment_ids"] = [k for k in expected if k not in selected]
    except Exception as exc:
        if isinstance(exc, UnitFailed):
            _worker_update(update, exc.output)
        manifest.update(status="partial", concat=None)
        update["artifacts"]["video_concat"] = None
        update["last_status"] = "partial"
        raise UnitFailed(str(exc), update) from exc
    manifest.update(status="subtitles_pending" if update["last_task"] == "subtitles.prepare" else "completed",
                    input_digest=revision, concat=result)
    if update["last_task"] == "subtitles.prepare":
        update["artifacts"]["subtitles"]["clean_video"] = result
    else:
        update["last_status"] = "completed"
    update["artifacts"]["video_concat"] = result
    await _publish(runtime, writer, config, "video_concat", result, "video_concat")
    await _publish(runtime, writer, config, "render_manifest", manifest, "render")
    return update


async def run_episode_media(state, runtime, writer, config, *, phase, targets=None):
    """Perform one host-authorized media phase, optionally retrying just the selected units."""
    if phase in {"first_frames", "videos", "delivery"} and not _ids(state, phase):
        raise ValueError("请先保存本版摄影分组，再制作首帧、视频或成片")
    if phase == "layout_images":
        a = state["artifacts"]
        specs = set(_ids(state, phase))
        if (a.get("story_spec") or {}).get("scenes"):
            if set(layout_ids(a)) != specs:
                raise ValueError("平面图规格必须与本集的重要地点一致")
        elif not specs:
            raise ValueError("请先保存本集的平面图规格")
    if phase == "asset_images":
        keys = _targets(state, phase, targets)
        a = state["artifacts"]
        derived = [k for k in keys if _variant_base(a, k)]
        primary = [k for k in keys if k not in derived]
        if primary and derived:
            # New variations rely on the actual generated subject, including when both
            # are requested in a single review turn. The per-image journals span both batches.
            first = await _images(state, runtime, writer, config, phase, primary)
            following = {**state, "artifacts": {**a, **first["artifacts"]}}
            try:
                second = await _images(following, runtime, writer, config, phase, derived)
            except UnitFailed as exc:
                _worker_update(first, exc.output)
                first["last_status"] = "partial"
                raise UnitFailed(str(exc), first) from exc
            _worker_update(first, second)
            return await _require_complete_images(state, runtime, writer, config, phase, first)
    if phase in IMAGE_KEYS:
        result = await _images(state, runtime, writer, config, phase, targets)
        return await _require_complete_images(state, runtime, writer, config, phase, result)
    if phase == "videos":
        return await _videos(state, runtime, writer, config, targets)
    if phase == "delivery":
        return await _deliver(state, runtime, writer, config)
    raise ValueError("未知单集媒体阶段")


async def _require_complete_images(state, runtime, writer, config, phase, result):
    rows = result["artifacts"][IMAGE_KEYS[phase]]
    working = {**state, "artifacts": {**state["artifacts"], **result["artifacts"]}}
    missing = [key for key in _ids(working, phase) if key not in rows or (
        phase == "asset_images" and rows[key].get("portrait_evidence")
        and rows[key]["revision"] != _image_job(working, phase, key)[1])]
    if missing:
        _retain_image_failures(state, result, phase, missing)
        result["last_status"] = "partial"
        manifest = result["artifacts"]["render_manifest"]
        manifest["status"] = "partial"
        await _publish(runtime, writer, config, "render_manifest", manifest, "render")
        raise UnitFailed("尚有图像未完成：" + "、".join(missing), result)
    return result


async def _videos(state, runtime, writer, config, targets):
    from chain_parallelism.creative.episode_v2_workflow import validate_groups

    # A restored checkpoint can predate the author's validation. Check the entire
    # timeline before resolving references or reserving even the first paid job.
    validate_groups(state)
    a = state["artifacts"]
    groups = a["video_groups"]["groups"]
    jobs = [_video_job(state, g) for g in groups]
    selected = set(_targets(state, "videos", targets))
    manifest = deepcopy(a.get("render_manifest") or {})
    previous_rows = manifest.get("segments") or {}
    rows = manifest["segments"] = {s.segment_id: previous_rows[s.segment_id] for s, rev, _ in jobs
                                   if (manifest.get("segments", {}).get(s.segment_id) or {}).get("input_digest") == rev}
    seal = {"segment_ids": [g["segment_id"] for g in groups],
            "segment_digests": {s.segment_id: rev for s, rev, _ in jobs}}
    seal["digest"] = digest(seal)
    plot = _plot(jobs)
    manifest.update(workflow="episode_v2", segment_versions=seal["segment_digests"],
                    input_digest=seal["digest"], seal_digest=seal["digest"])
    update = {"artifacts": {"video_seal": seal, "render_manifest": manifest, "plot": plot},
              "last_task": "video_worker", "last_status": "candidate"}
    if previous_rows != rows:
        manifest["concat"] = None
        update["artifacts"].update(video_concat=None, subtitles=None)
    await _publish(runtime, writer, config, "plot", plot, "plot")
    if state["request"]["production"].get("stop_after") == "plot":
        return {**update, "last_task": "plot"}
    # Validate source bytes before the first paid video POST.
    deps = runtime.context
    checked = set()
    for segment, _, sources in jobs:
        if segment.segment_id in selected:
            for source in sources:
                if source["revision"] not in checked:
                    await _verify_image(deps.reporter.store, deps.task_id, source["resource_id"], source)
                    checked.add(source["revision"])

    async def run_one(segment, revision, sources, predecessor, submitted):
        await predecessor.wait()
        sid = segment.segment_id
        payload = {"provider": DIRECT, "segment": segment.model_dump(),
                   "dialog_language": state["request"].get("output_language", "zh-Hans")}
        previous = rows.get(sid, {}).get("result")
        if previous:
            payload["previous"] = previous
        row = {"input_digest": revision, "spec_digest": revision, "segment": segment.model_dump(),
               "source_revisions": sources}

        def capture(event):
            video = event.get("video")
            if event.get("type") == "video_update" and video and video["segment_id"] == sid:
                if video.get("task_id"):
                    submitted.set()
                rows[sid] = {**row, "result": deepcopy(video)}
                update["artifacts"]["video_" + sid] = deepcopy(video)
            writer(event)

        try:
            action = recorded_node("generate", generate_video, record_stage="video_generation", record_unit=sid)
            result = await action({"video_job": payload}, _runtime(runtime, revision), capture, config)
            _worker_update(update, result)
            video = result["artifacts"]["video_" + sid]
            rows[sid] = {**row, "result": video}
            if video["status"] != "succeeded" or video.get("error"):
                raise ValueError(f"{sid} 视频未完成：{video.get('error') or video['status']}")
        except UnitFailed as exc:
            _worker_update(update, exc.output)
            video = update["artifacts"].get("video_" + sid)
            if video:
                rows[sid] = {**row, "result": video}
            raise
        finally:
            submitted.set()

    batch = [job for job in jobs if job[0].segment_id in selected]
    gates = [asyncio.Event() for _ in range(len(batch) + 1)]
    gates[0].set()
    results = await asyncio.gather(*(run_one(*job, gates[i], gates[i + 1]) for i, job in enumerate(batch)),
                                   return_exceptions=True)
    for (segment, _, _), exc in zip(batch, results, strict=True):
        if isinstance(exc, asyncio.CancelledError):
            raise exc
        if isinstance(exc, Exception) and segment.segment_id not in rows:
            # 不能用伪造的供应商回执覆盖原账本。仅用于生成本次错误摘要。
            update.setdefault("video_failures", {})[segment.segment_id] = {
                "status": "unknown", "error": type(exc).__name__,
            }
    videos = [rows[sid]["result"] for sid in seal["segment_ids"] if sid in rows]
    error = next((v for v in results if isinstance(v, BaseException)), None)
    unresolved = [sid for sid in seal["segment_ids"] if rows.get(sid, {}).get("result", {}).get("status") != "succeeded"
                  or rows[sid]["result"].get("error")]
    if not error and unresolved:
        error = ValueError("尚有分段视频未完成：" + "、".join(unresolved))
    manifest["status"] = "partial" if error else "videos_ready"
    summary = {"videos": videos, "total": len(groups),
               "completed": sum(v["status"] == "succeeded" and not v.get("error") for v in videos),
               "provider": DIRECT}
    update["artifacts"]["video_worker"] = summary
    await _publish(runtime, writer, config, "video_worker", summary, "video_worker")
    await _publish(runtime, writer, config, "render_manifest", manifest, "render")
    if error:
        update["last_status"] = "partial"
        raise UnitFailed(str(error), update) from error
    return update
