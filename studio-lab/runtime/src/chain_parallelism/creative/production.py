"""Sealed chapter -> images -> videos -> film, without further model calls.

The existing paid workers remain the submission authority. This module compiles
their small request DTOs directly, not the retired stage evidence contracts.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from copy import copy, deepcopy
from dataclasses import asdict
from types import SimpleNamespace
from urllib.parse import urlsplit

from chain_parallelism.api_services.schemas import LEGACY_BYTE_IMAGE_MODEL, WanVideoRequest
from chain_parallelism.api_services.video import callback_payload
from chain_parallelism.api_services.video_routes import VideoCatalog, allowed_segment_seconds
from chain_parallelism.creative.character_image import (
    asset_visual_style,
    standalone_character_seal,
    was_standalone_character,
)
from chain_parallelism.creative.dialog_media import (
    editable_segments,
    effective_stop,
    media_failure_update,
    regeneration_counters,
    require_production_approval,
)
from chain_parallelism.creative.episode_dialog import enabled as episode_enabled
from chain_parallelism.creative.image_prompt import image_parameters
from chain_parallelism.creative.video_prompt import validate_final_prompt
from chain_parallelism.execution import UnitFailed
from chain_parallelism.infrastructure.storage import put_required_json
from chain_parallelism.llm_gateway.structured import emit_event
from chain_parallelism.media_worker.nodes import generate_image
from chain_parallelism.media_worker.recovery import image_job_spec, sealed_image_identity
from chain_parallelism.media_worker.schema import MediaResource
from chain_parallelism.orchestration.review_contract import SegmentEdit, approved_edits
from chain_parallelism.reference_cdn import read_reference_image
from chain_parallelism.reference_images import ReferenceImage, validate_task_references
from chain_parallelism.subtitles.policy import asr_subtitles_enabled, model_subtitles_enabled
from chain_parallelism.subtitles.service import deliver_subtitled_video
from chain_parallelism.tasks.recording import recorded_node
from chain_parallelism.video_concat.client import MAX_CLIPS, ConcatJobResult, validate_urls
from chain_parallelism.video_worker.contracts import VideoSegment
from chain_parallelism.video_worker.nodes import generate_video


def _digest(value):
    """按固定 JSON 编码计算内容摘要，供制作版本与付费任务恢复匹配使用。"""
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()


class _VersionedStore:
    """Change only output/journal names; original upload ownership stays intact."""

    def __init__(self, store, revision=""):
        """绑定原存储与制作版本，仅调整输出路径，不改变上传资源归属。"""
        self.store, self.revision = store, revision

    def __getattr__(self, name):
        """将未适配的存储操作原样委托给原存储对象。"""
        return getattr(self.store, name)

    def artifact_key(self, stage, task_id, name, **kwargs):
        """为图片提交生成不含日期的账本键，保证跨日恢复仍识别原付费请求。"""
        if stage == "image_jobs_v2":
            # Date-free reservation: a resume tomorrow cannot submit another image.
            return self.store.video_job_key(task_id, "ifc_image_" + name)
        return self.store.artifact_key(stage, task_id, name, **kwargs)

    def video_job_key(self, task_id, segment_id):
        """将制作版本加入视频账本键，隔离不同定稿对应的远端任务。"""
        return self.store.video_job_key(task_id, segment_id + "_ifc_" + self.revision)

    def media_key(self, task_id, name, **kwargs):
        """将版本标识插入媒体文件名，避免新版本归档覆盖已有产物。"""
        stem, dot, extension = name.rpartition(".")
        name = (stem if dot else name) + "_ifc_" + self.revision + (dot + extension if dot else "")
        return self.store.media_key(task_id, name, **kwargs)


class _ReporterView:
    """Delegate reporting, including hosts exposing a read-only store property."""

    def __init__(self, reporter, revision):
        """为报告器提供带制作版本的存储视图，保留原报告器实例。"""
        self.reporter = reporter
        self.store = _VersionedStore(reporter.store, revision)

    def __getattr__(self, name):
        """将报告、事件和阶段记录操作委托给原报告器。"""
        return getattr(self.reporter, name)


def _runtime(runtime, revision=""):
    """复制执行上下文并替换报告器存储视图，使媒体工具沿用原依赖和恢复规则。"""
    context = runtime.context
    reporter = _ReporterView(context.reporter, revision)
    if hasattr(context, "model_copy"):
        context = context.model_copy(update={"reporter": reporter})
    else:
        context = copy(context)
        context.reporter = reporter
    return SimpleNamespace(context=context)


def _plans(artifacts):
    """从创作产物中取出分段计划并按 index 排序，固定后续视频与合成顺序。"""
    return sorted(artifacts["shot_plan"].values(), key=lambda item: item["index"])


def _options(state):
    """合并供应商默认参数和任务中的视频、画幅、音频设置，返回实际执行选项。"""
    production = state["request"].get("production") or {}
    video = production.get("video") or {}
    provider = video.get("provider", "veyra-pro")
    params = VideoCatalog.get(provider).params.model_dump()
    params.update({k: v for k, v in video.items() if k != "provider" and v is not None})
    if not video.get("ratio") and production.get("aspect_ratio"):
        params["ratio"] = production["aspect_ratio"]
    if video.get("audio") is None:
        params["audio"] = production.get("audio_enabled", True)
    return provider, params


async def _verify_image(store, task_id, resource_id, image):
    """提交视频前从本任务的存储重新核实实际图的归属、资源 ID 和字节内容。"""
    if image.get("resource_id") != resource_id or not image.get("asset_id"):
        raise ValueError("实际图片与资产编号不匹配：" + resource_id)
    body, _ = await read_reference_image(store, image["s3_url"], task_id=task_id)
    if hashlib.sha256(body).hexdigest() != image.get("content_sha256"):
        raise ValueError("资产图片内容与生成记录不匹配：" + resource_id)


async def _render_image(state, runtime, writer, config, *, rid, seal, ref, previous, update):
    """独立角色图与整章制作使用相同的单图提交账本、校验和资产回执。"""
    artifacts = state["artifacts"]
    deps = runtime.context
    spec_digest = seal["asset_digests"][rid]
    if ref:
        ratio = (state["request"].get("production") or {}).get("aspect_ratio") or "16:9"
        generation = regeneration_counters(artifacts).get("images", {}).get(rid, 0)
        image_id = sealed_image_identity(artifacts, rid, spec_digest, ratio, asset_visual_style(state, rid),
                                         ref.model_dump(), generation)
    else:
        # 初次生成和失败重试从相同的封版规格取模型、提示词与账本键。
        prompt = image_job_spec(state, rid, seal=seal)
        image_id = prompt.asset_id
    if (previous.get("spec_digest") == spec_digest
            and (previous.get("image") or {}).get("asset_id") == image_id):
        image = previous["image"]
    elif ref:
        image = MediaResource(resource_id=rid, asset_id=image_id, source_type="uploaded",
            s3_url=ref.s3_uri, content_sha256=ref.content_hash,
            reference_source=ref, aspect_ratio=ratio).model_dump()
        await deps.reporter.put_artifact(image_id, image, stage="media_worker")
    else:
        action = recorded_node("generate", generate_image, record_stage="image_generation", record_unit=image_id)
        image_config = {**config, "configurable": {**config.get("configurable", {}), "image_tool_retry": True}}
        if episode_enabled(state):
            image_config["configurable"]["ifc_image_recovery_seal"] = seal["digest"]
        try:
            result = await action({"image_job": prompt.model_dump()}, _runtime(runtime), writer, image_config)
        except UnitFailed as exc:
            update["artifacts"].update(exc.output.get("artifacts", {}))
            raise
        update.setdefault("stage_record_refs", {}).update(result.get("stage_record_refs", {}))
        image = result["artifacts"]["image_" + image_id]
    await _verify_image(deps.reporter.store, deps.task_id, rid, image)
    update["artifacts"]["image_" + image_id] = image
    row = {"spec_digest": spec_digest, "image": image}
    if (state.get("dialog") or {}).get("phase") == "character_image" or was_standalone_character(artifacts, rid):
        row["origin"] = "character_image"
    return row


async def _render_character_image(state, runtime, writer, config):
    """只执行已确认的一个角色规格，成功后停在原章审阅，重放仍走同一图片账本。"""
    seal = standalone_character_seal(state)
    artifacts = state["artifacts"]
    rid = seal["resource_id"]
    deps = runtime.context
    if deps.media_worker is None:
        raise ValueError("图片执行器未配置")
    manifest = deepcopy(artifacts.get("render_manifest") or {})
    images = manifest.setdefault("images", {})
    update = {"artifacts": {}, "last_task": "media_worker", "last_status": "candidate"}
    try:
        images[rid] = await _render_image(state, runtime, writer, config, rid=rid, seal=seal, ref=None,
                                           previous=images.get(rid, {}), update=update)
    except Exception as exc:
        # 包括存储校验失败。保留已有付费回执，由审阅节点处理下一步。
        raise UnitFailed("角色图未完成：" + str(exc), update) from exc
    manifest.update(status="assets_ready", asset_versions={**manifest.get("asset_versions", {}),
                    rid: seal["asset_digests"][rid]})
    # 整章分镜未必立即引用这张角色图；保留回执供之后的制作规格复用。
    cache = artifacts.get("dialog_media_cache") or {}
    update["artifacts"].update(render_manifest=manifest,
        dialog_media_cache={**cache, "images": {**cache.get("images", {}), rid: images[rid]}},
        media_worker={"resources": [row["image"] for row in images.values()], "errors": []})
    await deps.reporter.put_artifact("render_manifest", manifest, stage="render")
    emit_event(writer, config, {"type": "artifact", "step": "render_manifest", "artifact": manifest})
    await deps.reporter.put_artifact("references", update["artifacts"]["media_worker"], stage="media_worker")
    update["dialog"] = {**state["dialog"], "mode": "review", "ready": True, "production_approval": "",
                        "media_failure": False, "message": "角色参考图已生成，可以沿用这位角色写本集剧本。"}
    return update


def _render_inputs(state, stop, provider, max_clips):
    """旧章使用整体封版，单集的图片阶段只依赖已审分镜及素材规格。"""
    from .artifacts import require_storyboard_seal

    artifacts = state["artifacts"]
    if not episode_enabled(state):
        return require_storyboard_seal(artifacts), _plans(artifacts)
    from .episode_artifacts import (
        image_seal,
        project_segment,
        require_image_seal,
        require_video_seal,
    )

    checked = require_image_seal(artifacts)
    production = state["request"]["production"]
    route = VideoCatalog.get(provider).paths
    image_seal(artifacts, production=production, max_clips=max_clips,
               min_references=route.min_reference_images, max_references=route.max_reference_images)
    if stop == "media_worker":
        return checked, []
    sealed = require_video_seal(artifacts)
    return sealed, [project_segment(artifacts, sid) for sid in sealed["segment_ids"]]


def _legacy_prompt(state, segment, labels, defaults):
    """按历史规则拼接已保存分镜的提示词，保持旧付费请求摘要与恢复匹配不变。"""
    production = state["request"].get("production") or {}
    spoken = defaults["audio"] and production.get("dialogue_enabled", True)
    subtitles = model_subtitles_enabled(production)
    story = state["artifacts"]["story_spec"]
    continuous = story.get("schema_version", 1) >= 2
    # Keep the legacy prompt byte-for-byte stable: its request digest identifies
    # already paid video jobs. New chapters use one action/dialogue timeline.
    prompt = segment["video_prompt"].strip()
    prompt += "\n\nVisual style: " + story["visual_style"]
    if continuous:
        outline = next(item for item in story["segments"]
                       if item["segment_id"] == segment["segment_id"])
        scene = next(item for item in story["scenes"] if item["scene_id"] == outline["scene_id"])
        prompt += ("\n\nScene: " + scene["setting"]
                   + "\nBlocking and screen direction: " + scene["blocking"]
                   + "\nOpening state: " + segment["entry_state"]
                   + "\nClosing state: " + segment["exit_state"])
        if segment["transition"] == "continue":
            prompt += "\nEntry transition: continue the preceding segment's final action and positions."
        else:
            prompt += "\nEntry transition: cut. " + segment["transition_reason"]
        prompt += ("\nKeep a continuous take unless an explicit camera direction motivates a cut. "
                   "Time blocks describe action progression, not cuts. Preserve the action, eyelines "
                   "and screen direction across blocks; never restart or repeat the action.")
    shot_lines = []
    for shot in segment["shots"]:
        shot_lines.append(f"{shot['start_seconds']:g}–{shot['end_seconds']:g}s: {shot['action']}")
        if shot.get("camera"):
            shot_lines.append("Camera: " + shot["camera"])
        if spoken or subtitles:
            for line in shot.get("dialogue", []):
                timing = ""
                if line.get("start_seconds") is not None and line.get("end_seconds") is not None:
                    timing = f"{line['start_seconds']:g}–{line['end_seconds']:g}s "
                mode = "Speech" if spoken else "Subtitle only"
                shot_lines.append(f"{mode} {timing}{line['speaker']}: {line['text']}")
    timeline_heading = "Action and dialogue timeline:" if continuous else "Shot timing and dialogue delivery:"
    prompt += "\n\n" + timeline_heading + "\n" + "\n".join(shot_lines)
    if labels:
        prompt += "\n\nReference images (in supplied order):\n" + "\n".join(labels)
    controls = []
    if not defaults["audio"]:
        controls.append("Silent video: no speech, music or sound effects.")
    elif not spoken:
        controls.append("No spoken dialogue or narration; do not turn written dialogue into speech.")
    if defaults["audio"]:
        if production.get("music_enabled") is not True:
            controls.append("No background music.")
        if production.get("sound_effects_enabled") is False:
            controls.append("No sound effects.")
    controls.append("Show subtitles using only the exact supplied dialogue; no invented text or labels."
        if subtitles else "No subtitles, captions, text cards or screen overlays; do not replace muted dialogue with text.")
    prompt += "\n\nProduction controls (override other prose):\n" + "\n".join(controls)
    return prompt


def compile_segment(state, segment, images):
    """将任务状态、一个定稿段及资产图片映射编译成视频执行合同。

    校验资产顺序、参考图数量、时长及供应商参数，仅在本地构造请求，不提交生成。
    新格式保留 Manager 的最终提示词，历史格式沿用原拼接规则以匹配已有付费任务。
    """
    provider, defaults = _options(state)
    production = state["request"].get("production") or {}
    assets = state["artifacts"]["asset_specs"]
    expected = segment["asset_ids"]
    if len(set(expected)) != len(expected) or any(key not in assets for key in expected):
        raise ValueError("段资产引用重复或不存在")
    call = VideoCatalog.get(provider)
    if not call.paths.min_reference_images <= len(expected) <= call.paths.max_reference_images:
        raise ValueError(f"{segment['segment_id']} 超出 {provider} 的参考图数量限制")
    allowed = allowed_segment_seconds(provider)
    if type(segment["duration_seconds"]) is not int or segment["duration_seconds"] not in allowed:
        raise ValueError(f"{provider} 可用的视频段长（秒）：{allowed}")
    fixed = production.get("generated_segment_duration_seconds")
    if fixed is not None and segment["duration_seconds"] != fixed:
        raise ValueError(f"{segment['segment_id']} 时长必须符合请求的固定镜长 {fixed} 秒")
    references = []
    labels = []
    for index, asset_id in enumerate(expected, 1):
        image = images[asset_id]
        if image["resource_id"] != asset_id or not image.get("s3_url"):
            raise ValueError("实际图片与资产编号不匹配")
        references.append({"url": image["s3_url"], "type": "reference_image"})
        labels.append(f"Image {index}: {asset_id} — {assets[asset_id]['name']}")
    if segment.get("video_prompt_format", "legacy_compiled") == "manager_final":
        prompt = validate_final_prompt(segment, production, audio=defaults["audio"])
    else:
        prompt = _legacy_prompt(state, segment, labels, defaults)
    request = WanVideoRequest.model_validate({**defaults, "prompt": prompt,
        "duration": segment["duration_seconds"], "media": references})
    request.to_payload()
    if call.paths.uses_callback:
        call.params = request
        callback_payload(call, check_urls=False)
    return VideoSegment(segment_id=segment["segment_id"],
        shot_ids=[shot["shot_id"] for shot in segment["shots"]],
        scene_ids=[key for key in expected if assets[key]["kind"] == "location"],
        duration=segment["duration_seconds"], resource_ids=expected,
        prompt=prompt, video_request=request, issues=[])


async def render_chapter(state, runtime, writer, config):
    """自动模式沿用失败重试；审阅模式将可恢复业务失败交还用户决定。"""
    try:
        from . import episode_v2_workflow

        if episode_v2_workflow.enabled(state):
            return await episode_v2_workflow.render(state, runtime, writer, config)
        return await _render_chapter(state, runtime, writer, config)
    except UnitFailed as exc:
        if (state.get("request", {}).get("production") or {}).get("interaction_mode", "auto") != "review":
            raise
        return media_failure_update(state, exc.output)


async def _render_chapter(state, runtime, writer, config):
    """读取已封版的章节状态，按停止位置执行图片、视频和成片合成并返回状态增量。

    先校验全部执行输入，再使用上下文中的媒体服务、存储和事件写入器完成制作。
    制作清单按版本持续保存；恢复时复用匹配结果，单项失败仍保留已完成产物与远端任务 ID。
    """
    # 在读取外部资源和提交付费任务之前核对用户对当前内容版本的确认。
    require_production_approval(state)
    if episode_enabled(state) and (state.get("dialog") or {}).get("phase") == "character_image":
        return await _render_character_image(state, runtime, writer, config)
    artifacts = state["artifacts"]
    regenerations = regeneration_counters(artifacts)
    specs = artifacts["asset_specs"]
    deps = runtime.context
    store = deps.reporter.store
    production = state["request"].get("production") or {}
    stop = (effective_stop(state) if production.get("interaction_mode", "auto") == "review"
            else production.get("stop_after", "video_concat"))
    provider, defaults = _options(state)
    concat_client = deps.video_concat.client if deps.video_concat is not None else None
    concat_limit = min(getattr(concat_client, "max_clips", MAX_CLIPS), MAX_CLIPS)
    episode = episode_enabled(state)
    use_bound_images = episode and stop != "media_worker"
    seal, plans = _render_inputs(state, stop, provider, concat_limit)
    required = list(seal["asset_digests"]) if episode else list(
        dict.fromkeys(key for segment in plans for key in segment["asset_ids"]))
    needs_subtitles = stop == "video_concat" and asr_subtitles_enabled(production)
    if needs_subtitles:
        # 封版后也做一次执行器预检，防止恢复任务在缺少字幕能力时先产生媒体费用。
        subtitle_client = getattr(getattr(deps, "video_concat", None), "client", None)
        if (getattr(deps, "asr_service", None) is None
                or not callable(getattr(subtitle_client, "prepare_subtitles", None))
                or not callable(getattr(subtitle_client, "burn_subtitles", None))):
            raise ValueError("后期字幕的 ASR 或 Lambda 执行器未配置。")
        if production.get("subtitle_review", "verbatim") == "llm" and getattr(deps, "srt_worker", None) is None:
            raise ValueError("SRT Worker 未配置，未开始付费媒体制作。")
    if stop == "video_concat" and len(plans) > concat_limit:
        raise ValueError(f"成片合成最多支持 {concat_limit} 段；未生成图片或视频")
    requested_total = production.get("total_duration_seconds")
    if requested_total is not None and requested_total != seal["total_duration_seconds"]:
        raise ValueError("封版时长与制作请求不一致")
    uploads = [ReferenceImage.model_validate(item) for item in state["request"].get("reference_images", [])]
    validate_task_references(uploads, deps.task_id)
    references = {item.reference_id: item for item in uploads}
    for key in required:
        ref = specs[key].get("reference_id")
        if ref and regenerations.get("images", {}).get(key):
            raise ValueError("上传参考图不能原样重抽，请先修改资产以使用生成图片。")
        if not ref:
            image_parameters(specs[key], production, asset_visual_style(state, key))
        if ref and ref not in references:
            raise ValueError("资产指向不存在的上传参考图：" + key)
        if ref and references[ref].category != {"character": "character", "location": "scene"}.get(specs[key]["kind"]):
            raise ValueError("资产与上传参考图类别不匹配：" + key)
    for reference_id in {specs[key].get("reference_id") for key in required} - {None}:
        if not reference_id:
            continue
        reference = references[reference_id]
        body, _ = await read_reference_image(store, reference.s3_uri, task_id=deps.task_id)
        if hashlib.sha256(body).hexdigest() != reference.content_hash:
            raise ValueError("上传参考图内容已改变：" + reference_id)
    if not episode:
        # 历史合同在生图之前已有完整视频提示词，预检保留原逻辑。
        placeholders = {key: {"resource_id": key, "s3_url": "s3://validation/" + key} for key in required}
        for segment in plans:
            compile_segment(state, segment, placeholders)
    if not use_bound_images and any(not specs[key].get("reference_id") for key in required) and deps.media_worker is None:
        raise ValueError("图片执行器未配置")
    if stop not in {"media_worker", "plot"} and deps.video_worker is None:
        raise ValueError("视频执行器未配置")
    revision_input = {"seal": seal["digest"], "video": defaults, "provider": provider,
        "aspect_ratio": production.get("aspect_ratio"),
        # 后期字幕开关不改变原始视频请求，也不应让已完成媒体失效。
        "controls": {key: (False if key == "subtitles_enabled" and production.get("subtitle_mode") == "asr"
                           else production.get(key)) for key in (
            "dialogue_enabled", "music_enabled", "sound_effects_enabled", "subtitles_enabled")},
        "dialog_language": state["request"].get("output_language", "zh-Hans"),
        "references": {key: value.model_dump() for key, value in references.items()}}
    image_model = production.get("image_model", LEGACY_BYTE_IMAGE_MODEL)
    if image_model != LEGACY_BYTE_IMAGE_MODEL:
        revision_input["image_model"] = image_model
    if regenerations:
        # 未重抽的历史任务不增加字段，保持原付费缓存键完全一致。
        revision_input["regenerations"] = regenerations
    revision = _digest(revision_input)
    key = store.video_job_key(deps.task_id, "ifc_render_" + revision)
    saved = await store.get_json(key) or {}
    if saved and (saved.get("input_digest") != revision or saved.get("seal_digest") != seal["digest"]):
        raise ValueError("已有制作清单与当前定稿或制作参数不一致，未覆盖")
    manifest = {"version": 1, "seal_digest": seal["digest"], "input_digest": revision,
        "asset_versions": seal["asset_digests"], "segment_versions": seal["segment_digests"],
        "status": "prepared", "images": deepcopy(saved.get("images", {})),
        "segments": deepcopy(saved.get("segments", {})), "concat": deepcopy(saved.get("concat"))}
    if episode:
        previous = artifacts.get("render_manifest") or {}
        # 单集图文共用任务内的真实素材；重新生图时仅为尚缺的资产补单。
        current_images = previous.get("images") or {}
        if use_bound_images:
            manifest["images"] = {rid: deepcopy(current_images[rid]) for rid in required}
            for rid, row in manifest["images"].items():
                await _verify_image(store, deps.task_id, rid, row["image"])
        else:
            manifest["images"].update({rid: deepcopy(row) for rid, row in current_images.items()
                if rid in required and row.get("spec_digest") == seal["asset_digests"][rid]})
        # 按输入摘要复用未受影响的视频；只在旧镜头仍属本次分组时投影它。
        current_segments = {sid: deepcopy(row) for sid, row in (previous.get("segments") or {}).items()
                            if sid in seal["segment_ids"]}
        if stop == "video_concat":
            # 包含缺段交付在内，始终保留用户刚审阅的整份片段状态。
            manifest["segments"] = current_segments
        else:
            for sid, row in current_segments.items():
                manifest["segments"].setdefault(sid, row)
    # Starting a resume must not erase the only durable copy of a remote task ID.
    # Each unit revalidates its input/content and replaces only its own entry.
    if ((not defaults["audio"] or production.get("dialogue_enabled") is False)
            and not model_subtitles_enabled(production)
            and any(shot.get("dialogue") for segment in plans for shot in segment["shots"])):
        manifest["warnings"] = ["对白保留在创作产物中；当前对白音轨与字幕均关闭，视频不呈现台词文字。"]
    update = {"artifacts": {"render_manifest": manifest}, "last_task": "render", "last_status": "candidate"}
    lock = asyncio.Lock()

    async def save(status=None):
        """在锁内更新并持久化制作清单，同时归档和发送快照事件供恢复及界面使用。"""
        async with lock:
            if status:
                manifest["status"] = status
            await put_required_json(store, key, deepcopy(manifest))
            await deps.reporter.put_artifact("render_manifest", manifest, stage="render")
            emit_event(writer, config, {"type": "artifact", "step": "render_manifest", "artifact": deepcopy(manifest)})

    async def batch(jobs, label):
        """等待一组并行单元全部结束；失败时保存部分清单，并携带已完成产物向上抛错。"""
        results = await asyncio.gather(*jobs, return_exceptions=True)
        errors = [result for result in results if isinstance(result, BaseException)]
        if errors:
            await save("partial")
            update["last_status"] = "partial"
            if any(isinstance(error, asyncio.CancelledError) for error in errors):
                raise asyncio.CancelledError()
            raise UnitFailed(label + "：" + str(errors[0]), update) from errors[0]

    async def image_job(asset_id):
        """把单图回执及时写回批量制作清单，避免其它资产失败时丢失进度。"""
        spec = specs[asset_id]
        prior = manifest["images"].get(asset_id, {}) if episode else {}
        if episode and not prior:
            prior = (artifacts.get("dialog_media_cache") or {}).get("images", {}).get(asset_id, {})
        row = await _render_image(state, runtime, writer, config, rid=asset_id, seal=seal,
                                  ref=references.get(spec.get("reference_id")), previous=prior, update=update)
        if manifest["images"].get(asset_id) != row:
            manifest["images"][asset_id] = row
            await save()

    await save()
    if not use_bound_images:
        await batch([image_job(asset_id) for asset_id in required], "资产未全部完成")
    images = {asset_id: item["image"] for asset_id, item in manifest["images"].items()}
    media = {"resources": [images[key] for key in required], "errors": []}
    update["artifacts"]["media_worker"] = media
    await deps.reporter.put_artifact("references", media, stage="media_worker")
    await save("assets_ready")
    if stop == "media_worker":
        if episode:
            from .episode_artifacts import freeze_image_bindings

            bindings = freeze_image_bindings({**artifacts, "render_manifest": manifest})
            update["artifacts"]["image_bindings"] = bindings
            await deps.reporter.put_artifact("image_bindings", bindings, stage="media_worker")
            emit_event(writer, config, {"type": "artifact", "step": "image_bindings", "artifact": bindings})
        update["last_task"] = "media_worker"
        if episode and production.get("stop_after") != "media_worker":
            from .episode_dialog import after_images

            update["dialog"] = after_images(state, update)
        return update

    segments = [compile_segment(state, segment, images) for segment in plans]
    plot = {"story_id": "ifc_chapter", "provider": provider,
        "create_path": VideoCatalog.get(provider).paths.create,
        "duration_seconds": sum(segment.duration for segment in segments),
        "request_ready": True, "segments": [segment.model_dump() for segment in segments]}
    update["artifacts"]["plot"] = plot
    await deps.reporter.put_artifact("plot", plot, stage="plot")
    if stop == "plot":
        update["last_task"] = "plot"
        if episode:
            update["dialog"] = {**state["dialog"], "mode": "done", "ready": False, "production_approval": ""}
        return update

    # 缺段交付只消费本次明确选择的已审成品。保留整章 plot 和制作账本，方便以后补段。
    selected_ids = (state.get("dialog") or {}).get("delivery_segments") if episode and stop == "video_concat" else None
    omitted_ids = []
    if selected_ids is not None:
        omitted_ids = [segment.segment_id for segment in segments if segment.segment_id not in selected_ids]
        segments = [segment for segment in segments if segment.segment_id in selected_ids]
        if not segments or [segment.segment_id for segment in segments] != selected_ids:
            raise ValueError("交付片段与当前分组或审阅次序不一致")

    async def video_job(segment, submitted):
        """按分段与图片版本恢复或提交视频任务，持续保存远端结果和阶段记录供后续续跑。"""
        sid = segment.segment_id
        video_identity = {"provider": provider, "segment": segment.model_dump(),
            "spec_digest": seal["segment_digests"][sid],
            "image_versions": [manifest["images"][asset_id] for asset_id in segment.resource_ids],
            "dialog_language": state["request"].get("output_language", "zh-Hans")}
        if episode:
            # 用户已重新审阅且接口输入完全相同时，导演备注改动不必再付一次费用。
            video_identity = {"provider": provider, "segment": segment.model_dump(),
                "images": [[b["resource_id"], b["asset_id"], b["content_sha256"]]
                           for b in artifacts["image_bindings"][sid]["bindings"]],
                "dialog_language": state["request"].get("output_language", "zh-Hans")}
        regeneration = regenerations.get("videos", {}).get(sid, 0)
        if regeneration:
            video_identity["regeneration"] = regeneration
        scope = _digest(video_identity)
        if episode and stop == "video_concat":
            # 合成只能选用本轮用户看过的归档。相同输入的另一份历史结果也可能是不同成片。
            chosen = (artifacts.get("render_manifest") or {}).get("segments", {}).get(sid, {})
            video = chosen.get("result") or {}
            if chosen.get("input_digest") != scope or video.get("status") != "succeeded" or video.get("error"):
                raise ValueError("分段视频尚未准备好，请先确认实际视频：" + sid)
            manifest["segments"][sid] = deepcopy(chosen)
            return
        prior = saved.get("segments", {}).get(sid, {})
        if prior.get("input_digest") != scope:
            prior = (artifacts.get("render_manifest") or {}).get("segments", {}).get(sid, {})
        if prior.get("input_digest") != scope:
            # 审阅修订从当前视图移除了失效结果；仅匹配完整摘要才可复用历史缓存。
            prior = (artifacts.get("dialog_media_cache") or {}).get("segments", {}).get(sid, {})
        payload = {"segment": segment.model_dump(), "provider": provider,
                   "dialog_language": state["request"].get("output_language", "zh-Hans")}
        if prior.get("input_digest") == scope:
            payload["previous"] = prior.get("result")
        action = recorded_node("generate", generate_video,
            record_stage="video_generation", record_unit=sid)

        def capture(event):
            """先把视频事件中的已知任务结果写入状态增量，再转发事件，保留账本写入失败时的恢复线索。"""
            # Keep a known provider ID even if the worker's strict journal write
            # throws. The enclosing UnitFailed output is a second durable source.
            if event.get("type") == "video_update" and event["video"]["segment_id"] == sid:
                video = deepcopy(event["video"])
                if video.get("task_id"):
                    # 此段已取得实际远端任务号，后续段可以提交，轮询和归档仍受并发数限制。
                    submitted.set()
                update["artifacts"]["video_" + sid] = video
                manifest["segments"][sid] = {"input_digest": scope,
                    "spec_digest": seal["segment_digests"][sid],
                    "segment": segment.model_dump(), "result": video}
            writer(event)

        try:
            result = await action({"video_job": payload}, _runtime(runtime, scope), capture, config)
        except UnitFailed as exc:
            result = exc.output
            if result.get("artifacts", {}).get("video_" + sid):
                update["artifacts"].update(result["artifacts"])
                manifest["segments"][sid] = {"input_digest": scope,
                    "spec_digest": seal["segment_digests"][sid], "segment": segment.model_dump(),
                    "result": result["artifacts"]["video_" + sid]}
                await save()
            raise
        update.setdefault("stage_record_refs", {}).update(result.get("stage_record_refs", {}))
        update["artifacts"].update(result["artifacts"])
        video = result["artifacts"]["video_" + sid]
        manifest["segments"][sid] = {"input_digest": scope,
            "spec_digest": seal["segment_digests"][sid], "segment": segment.model_dump(), "result": video}
        await save()
        if video["status"] != "succeeded" or video.get("error"):
            raise ValueError("视频段未完成：" + sid)

    async def submit_in_order(segment, predecessor, submitted):
        await predecessor.wait()
        try:
            await video_job(segment, submitted)
        finally:
            # 命中缓存、准备失败或网关结果未知也要让队列往后走；恢复仍使用原任务账本。
            submitted.set()

    # segments 来自已校验的 segment_1..N 封版顺序。门闩放在工作节点外，等待提交顺序不占并发槽。
    submissions = [asyncio.Event() for _ in range(len(segments) + 1)]
    submissions[0].set()
    await batch([submit_in_order(segment, submissions[i], submissions[i + 1])
                 for i, segment in enumerate(segments)], "视频未全部完成")
    videos = [manifest["segments"][segment.segment_id]["result"] for segment in segments]
    all_results = [manifest["segments"][sid]["result"] for sid in seal["segment_ids"] if sid in manifest["segments"]]
    update["artifacts"]["video_worker"] = {"videos": all_results, "total": len(seal["segment_ids"]),
        "completed": sum(v["status"] == "succeeded" and not v.get("error") for v in all_results), "provider": provider}
    await deps.reporter.put_artifact("videos", update["artifacts"]["video_worker"], stage="video_worker")
    await save("videos_ready")
    if stop == "video_worker":
        update["last_task"] = "video_worker"
        return update

    urls = []
    for segment, video in zip(segments, videos):
        if (video["segment_id"], video["shot_ids"], video["duration_seconds"]) != (segment.segment_id, segment.shot_ids, segment.duration):
            raise UnitFailed("视频编号、镜头或时长与定稿不匹配，未合成", update)
        url = video.get("s3_url") or video.get("video_url") or ""
        parsed = urlsplit(url)
        if parsed.scheme not in {"s3", "https", "http"} or not parsed.netloc or parsed.username or parsed.password:
            raise UnitFailed("视频缺少可用地址，未合成", update)
        urls.append(url)
    if len(urls) > 1:
        validate_urls(urls)
    segment_ids = [segment.segment_id for segment in segments]
    concat_inputs = {"segments": segment_ids, "urls": urls}
    edits = (state.get("dialog") or {}).get("delivery_edits") if episode else None
    cuts = None
    if edits:
        sources = [row for row in editable_segments(artifacts) if row["segment_id"] in segment_ids]
        edits = approved_edits(sources, [SegmentEdit.model_validate(edit) for edit in edits])
        concat_inputs["edits"] = edits
        by_segment = {edit["segment_id"]: edit["remove"] for edit in edits}
        cuts = [by_segment.get(sid, []) for sid in segment_ids]
    concat_digest = _digest(concat_inputs)
    try:
        cached = saved.get("concat") or {}
        if needs_subtitles:
            # 原来的拼接调用在这里由“拼接并抽音轨”取代，正常路径总共两次 Lambda。
            clean = cached if (cached.get("revision") == concat_digest and cached.get("status") == "succeeded") else None
            try:
                delivery = await deliver_subtitled_video(task_id=deps.task_id, urls=urls,
                    revision=concat_digest, segment_ids=[segment.segment_id for segment in segments],
                    runtime=runtime, writer=writer, config=config, clean_video=clean, phase="prepare",
                    **({"edits": edits, "cuts": cuts} if edits else {}))
            except UnitFailed as exc:
                update["artifacts"].update(exc.output.get("artifacts", {}))
                update.setdefault("stage_record_refs", {}).update(exc.output.get("stage_record_refs", {}))
                partial = update["artifacts"].get("subtitles", {})
                if partial.get("clean_video"):
                    manifest["concat"] = partial["clean_video"]
                    update["artifacts"]["video_concat"] = partial["clean_video"]
                raise
            update["artifacts"]["subtitles"] = delivery
            update.setdefault("stage_record_refs", {}).update(delivery.get("stage_record_refs", {}))
            concat = delivery["clean_video"]
            # 制作清单始终缓存无字幕版本；字幕失败/关闭时不污染原始视频的版本身份。
            manifest["concat"] = delivery["clean_video"]
        elif (cached.get("input_digest") == cached.get("revision") == concat_digest
                and cached.get("status") == "succeeded" and cached.get("output_uri")):
            concat = cached
        elif edits:
            if concat_client is None:
                raise ValueError("剪辑执行器未配置")
            concat = await concat_client.render_edits(task_id=deps.task_id, urls=urls, revision=concat_digest,
                edits=cuts, retry_failed=True)
            concat.update(segment_ids=segment_ids, edits=edits, duration_seconds=concat["duration_ms"] / 1000)
        else:
            if len(urls) == 1:
                result = ConcatJobResult(output_uri=urls[0], job_id="", mode="passthrough", request_id="", clip_count=1)
            else:
                if deps.video_concat is None:
                    raise ValueError("合成执行器未配置")
                client = deps.video_concat.client
                scoped = getattr(client, "for_revision", None)
                runner = scoped(concat_digest) if callable(scoped) else client
                result = await runner.run(task_id=deps.task_id, urls=urls)
            concat = {**asdict(result), "status": "succeeded", "input_digest": concat_digest,
                      "revision": concat_digest,
                      "segment_ids": [segment.segment_id for segment in segments]}
            if len(urls) == 1:
                concat["video_revision"] = manifest["segments"][segments[0].segment_id]["input_digest"]
        if omitted_ids:
            concat["omitted_segment_ids"] = omitted_ids
        if not needs_subtitles:
            manifest["concat"] = concat
            if production.get("subtitle_mode") == "asr":
                # 用户关闭后期字幕时清除当前交付投影，旧字幕文件仍在历史存档中。
                update["artifacts"]["subtitles"] = None
                emit_event(writer, config, {"type": "artifact", "step": "subtitles", "artifact": None})
        update["artifacts"]["video_concat"] = concat
        await deps.reporter.put_artifact("concat_result", concat, stage="video_concat")
        await save("subtitles_pending" if needs_subtitles else "completed")
    except Exception as exc:
        await save("partial")
        update["last_status"] = "partial"
        raise UnitFailed("成片合成未完成：" + str(exc), update) from exc
    emit_event(writer, config, {"type": "artifact", "step": "video_concat", "artifact": concat})
    update["last_task"] = "subtitles.prepare" if needs_subtitles else "video_concat"
    return update
