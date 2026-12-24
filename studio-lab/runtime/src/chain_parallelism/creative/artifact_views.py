"""当前章节产物的只读白名单视图；不取网络、不轮询，也不把图片引用当作视觉观察。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin
from urllib.parse import urlsplit

from pydantic import BaseModel

from chain_parallelism.creative.contracts import AssetSpec, ShotPlan, StorySpec
from chain_parallelism.creative.episode_contracts import (
    BoundGroup,
    DirectorScene,
    DirectorShot,
    EpisodeStory,
    EpisodeVideoPlan,
    StoryEmotionCurve,
    VideoGroups,
)
from chain_parallelism.media_worker.uploads import is_cdn_upload
from chain_parallelism.subtitles.schema import SubtitleDocument

_DROP = object()
_ID = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,199}$")
_RESOURCE_ID = re.compile(r"^(?:character|location|prop)_[1-9][0-9]*$")
_IMAGE_ID = re.compile(r"^(?:image_[A-Za-z0-9_-]+|reference_[A-Za-z0-9_-]+|(?:character|location|prop)_[1-9][0-9]*)$")
_STATES = {"not_submitted", "preparation_failed", "submitting", "submitted", "pending", "running",
           "succeeded", "failed", "cancelled", "unknown", "skipped", "available"}
_SUBMITTED = {"submitted", "pending", "running", "succeeded", "failed", "cancelled", "unknown"}


class _SealView(BaseModel):
    """封镜目前用字典持久化，在读取边界明确其业务字段，不开放任意字典。"""

    schema_version: int
    version: int
    story_digest: str
    segment_ids: list[str]
    total_duration_seconds: int
    asset_digests: dict[str, str]
    segment_digests: dict[str, str]
    digest: str


IMAGE_FIELDS = (
    "asset_id", "resource_id", "name", "kind", "status", "status_source", "source_type",
    "design_prompt", "design_prompt_source", "prepared_prompt", "prepared_prompt_source",
    "submitted_prompt", "submitted_prompt_source", "reference_ids", "artifact_uri", "content_sha256",
    "description", "description_source", "visual_inspection", "error", "error_redacted", "error_type", "submission_status",
    "submission_attempt", "request_id", "record_uri", "aspect_ratio", "model", "appearance_id",
)
VIDEO_FIELDS = (
    "segment_id", "status", "status_source", "design_prompt", "design_prompt_source",
    "prepared_prompt", "prepared_prompt_source", "submitted_prompt", "submitted_prompt_source",
    "reference_ids", "reference_asset_ids", "shot_ids", "scene_ids", "duration_seconds",
    "artifact_uri", "request_id", "task_id", "record_uri", "submission_attempt", "error", "error_redacted", "error_type",
    "content_summary", "summary_source", "model", "aspect_ratio", "resolution", "audio",
)
SUBTITLE_FIELDS = (
    "status", "error", "error_redacted", "error_type", "format_version", "revision", "source_revision",
    "version", "source_digest", "duration_ms", "width", "height", "style", "cues", "warnings",
    "source_text", "asr", "review", "srt_uri", "ass_uri",
)
DELIVERY_FIELDS = ("status", "clean_video", "subtitled_video", "error", "error_redacted", "error_type")


def _map(value):
    return value if isinstance(value, Mapping) else {}


def _diagnostic(value: str) -> str:
    """异常文本也可能回显认证头、签名 URL 或图片数据；只展示脱敏后的业务文字。"""
    value = re.sub(r"(?i)data:[^\s,;]+(?:;[^\s,]+)*;base64,[A-Za-z0-9+/=\s]+", "[图片数据已隐藏]", value)
    value = re.sub(r"(?i)\b(?:Basic|Bearer)\s+[A-Za-z0-9._~+/=-]+", "[凭据已隐藏]", value)
    value = re.sub(r'''(?i)(["']?(?:api[_-]?key|app[_-]?(?:key|secret)|credential|password|access[_-]?token|secret)["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;}]+)''', r"\1[凭据已隐藏]", value)
    value = re.sub(r"https?://[^\s\"'<>]+", "[外部链接已隐藏]", value)
    return re.sub(r"[A-Za-z0-9+/]{256,}={0,2}", "[编码数据已隐藏]", value)


def _typed(value, annotation):
    """按模型注解递归投影，嵌套对象只保留已定义字段；不验证或补写业务默认值。"""
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is Annotated:
        return _typed(value, args[0])
    if origin in (Union, UnionType):
        for option in args:
            candidate = _typed(value, option)
            if candidate is not _DROP:
                return candidate
        return _DROP
    if origin is Literal:
        return value if value in args else _DROP
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return _model(value, annotation) if isinstance(value, Mapping) else _DROP
    if origin is list:
        if not isinstance(value, (list, tuple)):
            return _DROP
        return [item for raw in value if (item := _typed(raw, args[0])) is not _DROP]
    if origin is dict:
        if not isinstance(value, Mapping):
            return _DROP
        return {key: item for key, raw in value.items() if isinstance(key, str) and _ID.fullmatch(key)
                and not re.search(r"(?i)(secret|credential|password|token|api.?key)", key)
                and (item := _typed(raw, args[1])) is not _DROP}
    if annotation is str:
        # 剧本文字/提示词/字幕是证据；普通网址和剧情中的口令也必须逐字保留。
        return value if isinstance(value, str) else _DROP
    if annotation in (int, float):
        return value if type(value) in ((int, float) if annotation is float else (int,)) else _DROP
    if annotation is bool:
        return value if type(value) is bool else _DROP
    return None if annotation is type(None) and value is None else _DROP


def _model(value, model):
    return {name: projected for name, field in model.model_fields.items() if name in _map(value)
            and (projected := _typed(value[name], field.annotation)) is not _DROP}


def _pick(value, fields):
    """平面元数据也限制类型；字典不能伪装成错误文字或请求 ID 穿透白名单。"""
    result = {key: item for key in fields if (item := _map(value).get(key)) is not None
              and type(item) in (str, int, float, bool)}
    for key in ("error", "error_type"):
        if isinstance(result.get(key), str):
            clean = _diagnostic(result[key])
            if clean != result[key]:
                result["error_redacted"] = True
            result[key] = clean
    return result


def _uri(value):
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == "s3" and parsed.netloc and parsed.path not in ("", "/")
                and not (parsed.query or parsed.fragment or parsed.username or parsed.password)
                and not any(character.isspace() for character in value)):
            return value
    except ValueError:
        pass
    return None


def _refs(value):
    return [item for item in value if isinstance(item, str) and _ID.fullmatch(item)] if isinstance(value, list) else []


def _stable_refs(value, *names):
    return {name: uri for name in names if (uri := _uri(_map(value).get(name)))}


def _status(raw, *, artifact=False, absent="unknown"):
    value = raw.get("submission_status") or raw.get("status")
    # available 只说明存在归档产物，不声称供应商成功，更不代表已经看过画面。
    return value if isinstance(value, str) and value in _STATES else "available" if artifact else absent


def _rows(value):
    return value.values() if isinstance(value, Mapping) else value if isinstance(value, list) else ()


def _images(artifacts, specs, manifest):
    chosen = {}

    def put(raw, source, resource_id=None):
        raw = _map(raw)
        rid = raw.get("resource_id") or resource_id
        rid = rid if isinstance(rid, str) and _RESOURCE_ID.fullmatch(rid) else None
        aid = raw.get("asset_id")
        aid = aid if isinstance(aid, str) and _IMAGE_ID.fullmatch(aid) else None
        if not rid and not aid:
            return
        spec = _map(specs.get(rid))
        uri = raw["s3_url"] if is_cdn_upload(raw) else _uri(raw.get("s3_url"))
        status = _status(raw, artifact=bool(uri))
        row = {"status": status, "status_source": source, "visual_inspection": "not_performed"}
        if aid:
            row["asset_id"] = aid
        row.update(_pick(raw, ("resource_id", "source_type", "content_sha256", "error", "error_type",
                               "submission_status", "submission_attempt", "request_id", "aspect_ratio", "model")))
        if isinstance(rid, str) and _ID.fullmatch(rid):
            row["resource_id"] = rid
        row.update(_pick(spec, ("name", "kind")))
        row.update(_stable_refs(raw, "record_uri"))
        if uri:
            row["artifact_uri"] = uri
        if isinstance(spec.get("image_prompt"), str):
            row.update(design_prompt=spec["image_prompt"], design_prompt_source=f"asset_specs.{rid}.image_prompt")
        if isinstance(raw.get("prompt"), str) and raw["prompt"]:
            row.update(prepared_prompt=raw["prompt"], prepared_prompt_source=source + ".prompt")
            explicit = raw.get("submission_status") or raw.get("status")
            if raw.get("source_type") != "uploaded" and (uri or isinstance(explicit, str) and explicit in _SUBMITTED):
                row.update(submitted_prompt=row["prepared_prompt"], submitted_prompt_source=source + ".prompt")
        reference = _map(raw.get("reference_source"))
        row["reference_ids"] = _refs([spec.get("reference_id"), reference.get("reference_id")])
        appearance = _map(raw.get("appearance"))
        row.update(_pick(appearance, ("appearance_id",)))
        if isinstance(spec.get("description"), str):
            row.update(description=spec["description"], description_source=f"asset_specs.{rid}.description")
        # 主查询沿用设计资源 ID；生成结果换 image_HASH 时，不改变 Manager 的读取地址。
        # 历史记录无法关联资源时，才保留 image ID 作为显式 orphan 查询键。
        chosen[rid or aid] = row

    media = _map(artifacts.get("media_worker"))
    scope = set(_map(manifest.get("asset_versions"))) | set(_map(manifest.get("images")))
    for name in ("resources", "errors"):
        for raw in _rows(media.get(name)):
            # 新制作清单已声明的资源不从旧汇总补结果，错误也必须有同代来源。
            rid = _map(raw).get("resource_id")
            if not isinstance(rid, str) or rid not in scope:
                put(raw, f"media_worker.{name}")
    for key, raw in artifacts.items():
        if isinstance(key, str) and key.startswith(("image_", "failure_")):
            rid = _map(raw).get("resource_id")
            if isinstance(rid, str) and rid in scope:
                if key.startswith("failure_"):
                    # 独立 failure 没有当前生成身份，不能把历史失败/提交正文混入新版。
                    # 只暴露当前状态未知；不捏造 image_HASH，也不丢失当前设计的读取入口。
                    put({"resource_id": rid}, f"render_manifest.asset_versions.{rid}")
                continue
            put(raw, key)
    for rid, entry in _map(manifest.get("images")).items():
        # 同一资源有新清单记录时，不让历史错误/旧图片盖住当前版本。
        entry = _map(entry)
        field = next((name for name in ("image", "result", "failure") if isinstance(entry.get(name), Mapping)), None)
        raw = entry[field] if field else entry
        expected = _map(manifest.get("asset_versions")).get(rid)
        if ((expected and entry.get("spec_digest") and expected != entry["spec_digest"])
                or (_map(raw).get("resource_id") and _map(raw)["resource_id"] != rid)):
            put({"resource_id": rid}, f"render_manifest.asset_versions.{rid}")
            continue
        aid = _map(raw).get("asset_id")
        chosen = {key: row for key, row in chosen.items() if row.get("resource_id") != rid
                  and not (isinstance(aid, str) and row.get("asset_id") == aid)}
        put(raw, f"render_manifest.images.{rid}" + (f".{field}" if field else ""), rid)
    return chosen


def _videos(artifacts, plans, manifest):
    chosen = {}
    source_name = "video_plan" if _map(artifacts.get("story_spec")).get("schema_version") == 3 else "shot_plan"
    compiled = {raw.get("segment_id"): raw for raw in _rows(_map(artifacts.get("plot")).get("segments"))
                if isinstance(raw, Mapping) and isinstance(raw.get("segment_id"), str)}

    def put(sid, raw, source, segment=None, absent="unknown"):
        if not isinstance(sid, str) or not re.fullmatch(r"segment_[1-9][0-9]*", sid):
            return
        raw, segment, plan = _map(raw), _map(segment), _map(plans.get(sid))
        request = _map(segment.get("video_request"))
        status = _status(raw, absent=absent)
        row = {"segment_id": sid, "status": status, "status_source": source}
        row.update(_pick(raw, ("task_id", "request_id", "submission_attempt", "duration_seconds", "error", "error_type")))
        row.update(_stable_refs(raw, "record_uri"))
        if uri := _uri(raw.get("s3_url")):
            row["artifact_uri"] = uri
        for key in ("shot_ids", "scene_ids"):
            if key in raw or key in segment:
                row[key] = _refs(raw.get(key, segment.get(key)))
        bindings = segment.get("reference_bindings") or plan.get("bindings", [])
        row["reference_ids"] = _refs(segment.get("resource_ids", plan.get("asset_ids", [
            _map(binding).get("resource_id") for binding in _rows(bindings)])))
        row["reference_asset_ids"] = _refs([_map(binding).get("asset_id") for binding in _rows(bindings)])
        if isinstance(plan.get("video_prompt"), str):
            row.update(design_prompt=plan["video_prompt"], design_prompt_source=f"{source_name}.{sid}.video_prompt")
        prompt = request.get("prompt") if isinstance(request.get("prompt"), str) else segment.get("prompt")
        if isinstance(prompt, str) and prompt:
            path = (source + ".segment" if source.startswith("render_manifest.") else f"plot.segments.{sid}")
            path += ".video_request.prompt" if "prompt" in request else ".prompt"
            row.update(prepared_prompt=prompt, prepared_prompt_source=path)
            if isinstance(raw.get("status"), str) and raw["status"] in _SUBMITTED:
                row.update(submitted_prompt=row["prepared_prompt"], submitted_prompt_source=path)
        row.update(_pick(request, ("model", "resolution", "audio")))
        if isinstance(request.get("ratio"), str):
            row["aspect_ratio"] = request["ratio"]
        if "duration_seconds" not in row and type(plan.get("duration_seconds")) is int:
            row["duration_seconds"] = plan["duration_seconds"]
        chosen[sid] = row

    for sid in plans:
        put(sid, {}, source_name, absent="unknown" if manifest else "not_submitted")
    scope = set(_map(manifest.get("segment_versions"))) | set(_map(manifest.get("segments")))
    for raw in _rows(_map(artifacts.get("video_worker")).get("videos")):
        sid = _map(raw).get("segment_id")
        if isinstance(sid, str) and sid not in scope:
            put(sid, raw, "video_worker.videos", compiled.get(sid))
    for key, raw in artifacts.items():
        if isinstance(key, str) and key.startswith("video_") and key not in {"video_worker", "video_concat"}:
            sid = _map(raw).get("segment_id", key.removeprefix("video_"))
            if isinstance(sid, str) and sid not in scope:
                put(sid, raw, key, compiled.get(sid))
    for sid, entry in _map(manifest.get("segments")).items():
        entry = _map(entry)
        put(sid, entry.get("result", entry), f"render_manifest.segments.{sid}", entry.get("segment"))
    return chosen


def _current_subtitles(raw, manifest):
    """字幕属于无字幕成片版本；新清单存在时，旧章节字幕不能作为当前结果。"""
    raw = _map(raw)
    if not manifest:
        return raw
    clean = _map(manifest.get("concat"))
    revision = clean.get("revision")
    if not isinstance(revision, str) or not revision or raw.get("source_revision") != revision:
        return {}
    # 相同 source_revision 还必须没有矛盾的底片证据，避免残留对象拼成成功交付。
    previous = _map(raw.get("clean_video"))
    if previous.get("revision") and previous["revision"] != revision:
        return {}
    if (_uri(clean.get("output_uri")) and _uri(previous.get("output_uri"))
            and clean["output_uri"] != previous["output_uri"]):
        return {}
    return raw


def _subtitles(raw):
    if not isinstance(raw, Mapping) or not raw:
        return None
    row = _pick(raw, ("status", "error", "error_type", "format_version", "revision", "source_revision"))
    row.update(_model(raw.get("document"), SubtitleDocument))
    row.update(_stable_refs(raw, "srt_uri", "ass_uri"))
    transcript = _map(raw.get("transcript"))
    if isinstance(transcript.get("text"), str):
        row["source_text"] = transcript["text"]
    if isinstance(raw.get("asr"), Mapping):
        asr = raw["asr"]
        row["asr"] = {**_pick(asr, ("version", "provider", "status", "submission_status", "request_id",
                                    "call_id", "attempt", "audio_duration_ms", "audio_sha256", "error", "error_type")),
                      **_stable_refs(asr, "record_uri")}
    if isinstance(raw.get("review"), Mapping):
        review = raw["review"]
        row["review"] = {**_pick(review, ("revision", "attempt", "reused", "source_digest")),
                         **_stable_refs(review, "record_uri"),
                         "worker": _pick(review.get("worker"), ("version", "prompt_digest", "schema_digest")),
                         "model": _pick(review.get("model"), ("model", "protocol"))}
    return row


def _delivery(artifacts, manifest):
    subtitles = _current_subtitles(artifacts.get("subtitles"), manifest)
    clean = manifest.get("concat") if manifest else subtitles.get("clean_video")
    final = subtitles.get("final_video")
    if not subtitles and not manifest and not clean:
        clean = artifacts.get("video_concat")
    if not clean and not final and not subtitles and not manifest:
        return None

    def video(raw):
        if not isinstance(raw, Mapping) or not raw:
            return None
        result = _pick(raw, ("status", "job_id", "request_id", "revision", "mode", "duration_ms",
                             "duration_seconds", "width", "height", "clip_count", "error", "error_type"))
        result.update(_stable_refs(raw, "output_uri", "record_uri"))
        result.setdefault("status", "available" if result.get("output_uri") else "unknown")
        if "segment_ids" in raw:
            result["segment_ids"] = _refs(raw["segment_ids"])
        return result

    return {"status": "unknown", **_pick(subtitles or manifest, ("status", "error", "error_type")),
            "clean_video": video(clean), "subtitled_video": video(final)}


def artifact_views(state) -> dict[str, tuple[Any, tuple[str, ...], bool]]:
    """只投影调用者注入的当前章节状态；返回独立数据，不复用或改变原始嵌套对象。"""
    state = _map(state)
    artifacts = dict(state)
    artifacts.update(_map(state.get("artifacts")))
    workflow = _map(_map(state.get("request")).get("production")).get("review_workflow")
    episode = (_map(artifacts.get("story_spec")).get("schema_version") == 3 or
               workflow in {"episode_v1", "episode_v2"})
    plan_key = "video_plan" if episode else "shot_plan"
    specs, plans, manifest = (_map(artifacts.get(name)) for name in ("asset_specs", plan_key, "render_manifest"))
    views = {}
    models = [("story_spec", EpisodeStory if episode else StorySpec, False), ("asset_specs", AssetSpec, True)]
    if episode:
        models.extend([("story_emotion_curve", StoryEmotionCurve, False),
                       ("director_storyboard", DirectorScene, True), ("video_groups", VideoGroups, False),
                       ("image_seal", _SealView, False), ("image_bindings", BoundGroup, True),
                       ("video_plan", EpisodeVideoPlan, True), ("video_seal", _SealView, False)])
    else:
        models.extend([("shot_plan", ShotPlan, True), ("storyboard_seal", _SealView, False)])
    for name, model, collection in models:
        raw = artifacts.get(name)
        pattern = {"director_storyboard": _ID, "asset_specs": _RESOURCE_ID}.get(name, re.compile(r"^segment_[1-9][0-9]*$"))
        value = ({key: _model(item, model) for key, item in _map(raw).items()
                  if isinstance(key, str) and pattern.fullmatch(key) and isinstance(item, Mapping)}
                 if collection else _model(raw, model) if isinstance(raw, Mapping) and raw else None)
        if model is _SealView and value:
            for field, pattern in (("asset_digests", r"(?:character|location|prop)_[1-9][0-9]*"),
                                   ("segment_digests", r"segment_[1-9][0-9]*")):
                if field in value:
                    value[field] = {key: item for key, item in value[field].items() if re.fullmatch(pattern, key)
                                    and re.fullmatch(r"[a-f0-9]{64}", item)}
        if name in {"image_bindings", "video_plan"}:
            for item in value.values():
                for binding in item.get("bindings", []):
                    if not _uri(binding.get("s3_url")):
                        binding.pop("s3_url", None)
        views[name] = (value, tuple(model.model_fields), collection)
    if episode:
        # 镜号跨场次稳定，可在回复“只改镜 2”时仅取这一镜。按场保存仍由 scene 版本保护。
        shots = {shot["shot_id"]: shot for scene in views["director_storyboard"][0].values()
                 for shot in scene.get("shots", []) if isinstance(shot.get("shot_id"), str) and _ID.fullmatch(shot["shot_id"])}
        views["director_shots"] = (shots, tuple(DirectorShot.model_fields), True)
    if workflow == "episode_v2" or "layout_specs" in artifacts:
        records = {
            "director_estimate": ("estimated_ms", "reason", "story_version", "version"),
            "layout_specs": ("scene_id", "layout_id", "image_prompt", "version"),
            "asset_variants": ("subject_id", "variant_id", "scene_id", "required"),
            "prompt_pairs": ("segment_id", "scene_id", "layout_id", "image_prompt", "video_prompt", "shot_end_seconds",
                             "reference_ids", "video_references", "direction_digest", "version"),
        }
        if artifacts.get("portrait_evidence"):
            records["portrait_evidence"] = ("visible_features", "user_styling", "version", "reference_id", "portrait_version_id")
        for name, fields in records.items():
            raw = _map(artifacts.get(name))
            if name == "director_estimate":
                views[name] = (_pick(raw, fields) if raw else None, fields, False)
            else:
                items = {}
                for key, row in raw.items():
                    if isinstance(key, str) and _ID.fullmatch(key):
                        items[key] = _pick(row, fields)
                        if name == "prompt_pairs":
                            if "layout_id" in row and row["layout_id"] is None:
                                items[key]["layout_id"] = None
                            items[key]["reference_ids"] = _refs(row.get("reference_ids"))
                            items[key].pop("video_references", None)
                            if isinstance(row.get("video_references"), list):
                                items[key]["video_references"] = [
                                    {"resource_id": r["resource_id"], "revision": r["revision"]}
                                    for r in row["video_references"] if isinstance(r, Mapping)
                                    and isinstance(r.get("resource_id"), str) and _RESOURCE_ID.fullmatch(r["resource_id"])
                                    and isinstance(r.get("revision"), str) and re.fullmatch(r"[a-f0-9]{64}", r["revision"])]
                            items[key]["shot_end_seconds"] = [v for v in row.get("shot_end_seconds", ())
                                                              if type(v) in (float, int)]
                views[name] = (items, fields, True)
        views["director_draft"] = ({k: _model(row, DirectorScene)
                                    for k, row in _map(artifacts.get("director_draft")).items()
                                    if isinstance(k, str) and _ID.fullmatch(k)}, tuple(DirectorScene.model_fields), True)
        for name in ("layout_images", "variant_images", "first_frames"):
            fields = ("revision", "resource_id", "content_sha256", "s3_url")
            if name == "variant_images":
                fields += ("portrait_evidence",)
            rows = {}
            for k, row in _map(artifacts.get(name)).items():
                if isinstance(k, str) and _ID.fullmatch(k):
                    image = _map(row.get("image"))
                    rows[k] = {**_pick(row, ("revision",)), **_pick(image, ("resource_id", "content_sha256")),
                               **_stable_refs(image, "s3_url")}
                    if name == "variant_images" and is_cdn_upload(image):
                        rows[k]["s3_url"] = image["s3_url"]
                    if name == "variant_images" and row.get("portrait_evidence"):
                        rows[k]["portrait_evidence"] = _pick(row["portrait_evidence"], (
                            "visible_features", "user_styling", "version", "reference_id", "portrait_version_id",
                        ))
            views[name] = (rows, fields, True)
    views.update(images=(_images(artifacts, specs, manifest), IMAGE_FIELDS, True),
                 videos=(_videos(artifacts, plans, manifest), VIDEO_FIELDS, True),
                 subtitles=(_subtitles(_current_subtitles(artifacts.get("subtitles"), manifest)), SUBTITLE_FIELDS, False),
                 delivery=(_delivery(artifacts, manifest), DELIVERY_FIELDS, False))
    return views
