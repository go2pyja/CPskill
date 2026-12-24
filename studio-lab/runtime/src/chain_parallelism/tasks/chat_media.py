"""从本轮任务结算结果生成聊天记录。只复制已归档的媒体回执，不读取历史或签名。"""

import logging
import re
from urllib.parse import urlsplit

from chain_parallelism.media_worker.identity import digest
from chain_parallelism.media_worker.uploads import is_cdn_upload
from chain_parallelism.reference_cdn import is_cdn_image
from chain_parallelism.subtitles.policy import asr_subtitles_enabled

IMAGE_STAGES = {
    "layout": ("layout_images", "地点平面图"),
    "assets": ("variant_images", "资产图"),
    "frames": ("first_frames", "首帧图与视频提示词"),
    "character_image": ("images", "角色参考图"),
    "images": ("images", "资产图"),
}


def _archived(uri, video_revision=None):
    """拒绝外链、签名参数及归档文件名与本轮视频版本不一致的回执。"""
    if not isinstance(uri, str) or not uri.startswith("s3://") or re.search(r"[\s\\?#\x00-\x1f\x7f]", uri):
        return False
    try:
        parsed = urlsplit(uri)
        version = re.search(r"_ifc_([a-f0-9]{64})\.mp4$", parsed.path)
        return (parsed.hostname == parsed.netloc and bool(parsed.hostname)
                and (not version or version.group(1) == video_revision)
                and not any(part in {"", ".", ".."} for part in parsed.path[1:].split("/")))
    except ValueError:
        return False


def reference_attachments(references, selected_portraits=()):
    """任务创建时已校验归属的原图。定妆版本和原始字节摘要分别保留。"""
    selected = {row["reference_id"]: row for row in selected_portraits or ()}
    attachments = []
    for ref in references or ():
        rid, sha, uri = ref.get("reference_id"), ref.get("content_hash"), ref.get("s3_uri")
        if not rid or not sha or not (_archived(uri) or is_cdn_image(uri)):
            continue
        item = {"kind": "image", "item_id": rid, "asset_id": rid, "name": ref.get("name") or rid,
                "revision": sha, "content_sha256": sha, "storage_uri": uri}
        if portrait := selected.get(rid):
            item.update(version_id=portrait["version_id"], character_id=portrait["character_id"])
        attachments.append(item)
    return attachments


def _images(stage, result, review, *, complete=True):
    key, _ = IMAGE_STAGES[stage]
    # V1 只有制作清单，V2 的显示编号（如 segment_1）与实际 resource_id 可不同。
    source = (result.get("render_manifest") or {}) if key == "images" else result
    rows = source.get(key) or {}
    targets = review.get("target_ids") or sorted(rows)
    if stage == "character_image" and review.get("character_asset_id"):
        targets = [review["character_asset_id"]]
    settings = {}
    if stage == "layout":
        for scene in (result.get("story_spec") or {}).get("scenes") or ():
            settings.setdefault(scene.get("layout_id", scene.get("scene_id")), scene.get("setting"))
    attachments = []
    for target in targets:
        row = rows.get(target) or {}
        image = row.get("image") or {}
        aid, uri, sha = image.get("asset_id"), image.get("s3_url"), image.get("content_sha256")
        revision = row.get("revision") or (aid if key == "images" else None)
        cdn_upload = is_cdn_upload(image)
        if row.get("error") or not aid or not revision or not sha or not (_archived(uri) or cdn_upload):
            if complete:
                return []
            continue
        name = (result.get("asset_specs") or {}).get(target, {}).get("name") or image.get("resource_name") or target
        if stage == "layout":
            name = settings.get(target) or name
        elif stage == "frames":
            name = f"第 {target.removeprefix('segment_')} 段首帧"
        item = {"kind": "image", "item_id": target, "name": name, "asset_id": aid,
                "resource_id": image.get("resource_id") or target, "revision": revision,
                "storage_uri": uri, "content_sha256": sha}
        if cdn_upload:
            item["reference_id"] = image["reference_source"]["reference_id"]
        # 修改人物文字描述时可继续使用同一原图，画面版本不能随描述更新。
        if row.get("pixels_from_revision"):
            item["pixels_from_revision"] = row["pixels_from_revision"]
        if row.get("portrait_version_id"):
            item["version_id"] = row["portrait_version_id"]
        attachments.append(item)
    return attachments


def _segments(result, review, *, complete=True):
    rows = (result.get("render_manifest") or {}).get("segments") or {}
    targets = review.get("target_ids") or (result.get("video_seal") or {}).get("segment_ids")
    if not targets:
        # 等长编号按字典序排列，保证 segment_2 在 segment_10 之前，异步回执重放顺序稳定。
        targets = sorted(rows, key=lambda sid: (len(sid), sid))
    attachments = []
    for target in targets:
        row = rows.get(target) or {}
        video = row.get("result") or {}
        uri, revision = video.get("s3_url"), row.get("input_digest")
        if (video.get("status") != "succeeded" or video.get("error") or video.get("segment_id", target) != target
                or not revision or not _archived(uri, revision)):
            if complete:
                return []
            continue
        attachments.append({"kind": "video", "item_id": target, "asset_id": target,
                            "name": f"第 {target.removeprefix('segment_')} 段视频",
                            "storage_uri": uri, "revision": revision})
    return attachments


def gallery_attachments(gallery, result):
    """只绑定用户在本次已校验的审阅结果中明确选中的图片或视频。"""
    if not gallery or not gallery.get("items") or not result:
        return []
    kind, items = gallery["kind"], gallery["items"]
    review = {"target_ids": [item["id"] for item in items]}
    if kind == "videos":
        return _segments(result, review)
    if kind not in {"assets", "frames"}:
        return []
    attachments = _images(kind, result, review)
    for item, attachment in zip(items, attachments):
        if item.get("base_revision") and item["base_revision"] != attachment["revision"]:
            return []
    return attachments


def _delivery(result, production):
    video = result.get("video_concat") or {}
    uri = video.get("output_uri")
    revision = video.get("revision") or video.get("input_digest")
    # 直通成片的交付版本与实际文件所属的分段版本不同。
    archive = video.get("video_revision") if video.get("mode") == "passthrough" else revision
    if (video.get("status") not in {None, "succeeded", "completed"} or video.get("error")
            or not _archived(uri, archive) or not revision or video.get("input_digest", revision) != revision):
        return []
    subtitles = result.get("subtitles") or {}
    if asr_subtitles_enabled(production) or subtitles.get("clean_video"):
        if (subtitles.get("status") not in {None, "succeeded"}
                or (subtitles.get("final_video") or {}).get("output_uri") != uri):
            return []
    item = {"kind": "video", "item_id": "final_video", "asset_id": "final_video",
            "name": "播放成片", "storage_uri": uri, "revision": revision}
    if video.get("mode") == "passthrough" and video.get("video_revision"):
        item["video_revision"] = video["video_revision"]
    return [item]


def _subject(result):
    title = (result.get("story_spec") or {}).get("title")
    return "《" + title.strip("《》") + "》" if title else "本集"


def _completed(result, production):
    """自动模式没有中途的审阅消息，随结算一次保留本次实际返回的归档媒体。"""
    final = _delivery(result, production)
    stop = result.get("effective_stop_after") or production.get("stop_after")
    auto = production.get("interaction_mode") == "auto"
    images, segments = [], []
    if auto and (final or stop in {"media_worker", "plot", "video_worker"}):
        images = _images("images", result, {}, complete=False)
        if final or stop == "video_worker":
            segments = _segments(result, {}, complete=False)
    if final:
        return "delivery", f"{_subject(result)}的成片已完成。", final + images + segments
    if segments:
        return "videos", f"本集 {len(segments)} 个视频片段已完成。", segments + images
    if images:
        return "images", f"资产图已完成，共 {len(images)} 张。", images
    return None


def _review_content(result, review):
    stage = review["stage"]
    text = review.get("message") or (result.get("dialog") or {}).get("message")
    # 答疑或失败重试时保留真实回复，不能把上轮残留的产物作为本次交付。
    if review.get("reply_only") or review.get("retry"):
        return text, text, []
    attachments = []
    summary = ""
    if stage in IMAGE_STAGES:
        attachments = _images(stage, result, review)
        if attachments:
            summary = f"{IMAGE_STAGES[stage][1]}已完成，共 {len(attachments)} 张，请审阅。"
    elif stage == "videos":
        attachments = _segments(result, review)
        if attachments:
            summary = f"本集 {len(attachments)} 个视频片段已完成，请审阅。"
    elif stage == "story":
        story = result.get("story_spec") or {}
        synopsis = story.get("synopsis") or story.get("director_brief")
        if synopsis:
            version = f"第 {story['version']} 版" if story.get("version") else ""
            summary = f"{_subject(result)}的剧本{version}已完成，请审阅。"
            text = text or summary + "\n\n" + synopsis
    elif stage == "director":
        board = result.get("director_draft") or {}
        shots = [shot for scene in board.values() for shot in scene.get("shots") or ()]
        if shots:
            seconds = sum(shot["estimated_seconds"] for shot in shots)
            summary = f"导演分镜已完成，共 {len(shots)} 镜，预计 {seconds:g} 秒，请审阅。"
    return summary or text, text or summary, attachments


def _project(status, result, production):
    review = (result.get("clarification") or {}) if status == "awaiting_input" else {}
    if status == "completed":
        settled = _completed(result, production)
        if not settled:
            return None
        stage, text, attachments = settled
        summary = text
    elif status in {"error", "failed"}:
        # 终态只使用本轮已分类的安全提示，绝不附带原始报错或上轮成功的媒体。
        failure = result.get("media_error") or {}
        stage, text, attachments = failure.get("stage"), failure.get("message"), []
        summary = text
    elif review.get("kind") == "intake_clarification":
        stage = "clarification"
        attachments = []
        questions = [issue.get("question") for issue in review.get("issues") or ()]
        if not questions or not all(isinstance(q, str) and q.strip() for q in questions):
            return None
        summary, text = "制作中有待回答的问题。", "\n\n".join(questions)
    elif review.get("kind") == "chapter_review" and review.get("stage"):
        stage = review["stage"]
        summary, text, attachments = _review_content(result, review)
    else:
        return None
    if not isinstance(text, str) or not text.strip() or not isinstance(stage, str):
        return None
    revision = attachments[0]["revision"] if status == "completed" else review.get("revision") or review.get("interrupt_id")
    basis = digest([stage, revision, text, attachments])
    message = {"role": "assistant", "kind": "stage_notice", "stage": stage, "text": text,
               "summary": summary, "attachments": attachments, "revision": revision or basis, "basis": basis}
    if review.get("interrupt_id"):
        message["interrupt_id"] = review["interrupt_id"]
    return message


def project_notice(status, result, production, previous=None):
    """仅保存当前轮的助理原文和当时的全量附件。可用上次返回的 basis 识别重放。"""
    if status not in {"awaiting_input", "completed", "error", "failed"} or not isinstance(result, dict):
        return None
    try:
        message = _project(status, result, production or {})
    except (KeyError, TypeError, ValueError, AttributeError):
        # 与历史检查点兼容。旧版或损坏的可选产物不能阻断任务结算。
        logging.getLogger(__name__).warning("本次结算缺少可用于聊天记录的完整产物。")
        return None
    return message if message and message["basis"] != previous else None
