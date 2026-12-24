"""校验会话分段和最终成片的私有存储路径，并提供播放或下载地址。"""

from __future__ import annotations

import asyncio
import re
from urllib.parse import quote, urlsplit

from chain_parallelism.config import Settings
from chain_parallelism.tasks.errors import InvalidResource, ResourceForbidden, ResourceUnavailable, SessionConflict, TaskNotFound


def archived_segment_key(task_id, segment_id, source, revision, settings):
    """按任务、段号及版本验证 S3 对象；单段签名与批量导出沿用同一规则。"""
    if not re.fullmatch(r"segment_[1-9][0-9]*", segment_id):
        raise ResourceForbidden("生成段编号无效。")
    try:
        if (not isinstance(source, str) or not task_id or task_id in {".", ".."}
                or any(char in task_id for char in "/\\")
                or any(ord(char) < 32 or ord(char) == 127 for char in source + task_id)):
            raise ValueError("invalid segment URI")
        filename = f"{segment_id}.mp4"
        if revision is not None:
            if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision):
                raise ValueError("invalid segment revision")
            filename = f"{segment_id}_ifc_{revision}.mp4"
        uri = urlsplit(source)
        key = uri.path.removeprefix("/")
        prefix = settings.s3_prefix.strip("/")
        root = f"{prefix}/media/" if prefix else "media/"
        pattern = re.escape(root) + r"\d{4}-\d{2}-\d{2}/" + re.escape(task_id + "/" + filename)
        if (uri.scheme != "s3" or uri.netloc != settings.s3_bucket or uri.query or uri.fragment
                or not re.fullmatch(pattern, key)):
            raise ValueError("invalid segment URI")
    except (TypeError, ValueError) as exc:
        raise ResourceForbidden("视频不属于当前会话或当前分段版本。") from exc
    return key


async def segment_video_url(task_id, segment_id, item, revision, settings, store, *, download=False):
    """只签名当前制作清单登记的精确文件；旧任务兼容不带版本号的文件名。"""
    if not item or item.get("segment_id") != segment_id or item.get("status") != "succeeded":
        raise TaskNotFound("该生成段的当前版本还没有可播放的视频。")
    source = item.get("s3_url")
    if not source:
        raise SessionConflict("该分段尚未归档到任务的私有存储。")
    key = archived_segment_key(task_id, segment_id, source, revision, settings)
    try:
        if download:
            target = await asyncio.to_thread(store.client().generate_presigned_url, "get_object",
                Params={"Bucket": settings.s3_bucket, "Key": key, "ResponseContentType": "video/mp4",
                        "ResponseContentDisposition": f'attachment; filename="{segment_id}.mp4"'},
                ExpiresIn=300)
        else:
            target = await store.video_playback_url(key)
    except Exception as exc:
        raise ResourceUnavailable("S3 视频暂时无法读取。") from exc
    try:
        uri = urlsplit(target)
        if (uri.scheme != "https" or not uri.netloc or uri.username or uri.password
                or any(ord(char) < 32 or ord(char) == 127 for char in target)):
            raise ValueError("invalid playback URL")
    except (TypeError, ValueError) as exc:
        raise InvalidResource("视频尚无可播放的 HTTPS 地址，可查看结果清单中的原始 URI。") from exc
    return target


async def delivery_asset_url(row, subtitles, asset, settings, store, *, download=True):
    """只签名本任务已登记的字幕交付文件，不接受调用方提供的 URL。"""
    if asset not in {"clean_video", "subtitled_video", "srt"}:
        raise TaskNotFound("未知字幕交付文件。")
    if not isinstance(subtitles, dict):
        raise TaskNotFound("该任务尚无字幕交付产物。")
    if asset in {"clean_video", "subtitled_video"}:
        if asset == "subtitled_video" and subtitles.get("status") != "succeeded":
            raise TaskNotFound("带字幕成片尚未生成。")
        item = subtitles.get("clean_video" if asset == "clean_video" else "final_video")
        return await final_video_url(row, item, settings, store, download=download)
    source, revision, task_id = subtitles.get("srt_uri"), subtitles.get("revision"), row["task_id"]
    if not source:
        raise TaskNotFound("SRT 字幕尚未生成。")
    try:
        if not isinstance(source, str) or any(ord(c) < 32 or ord(c) == 127 for c in source):
            raise ValueError("invalid subtitle URI")
        if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{64}", revision):
            raise ValueError("invalid subtitle revision")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", task_id):
            raise ValueError("invalid task id")
        uri = urlsplit(source)
        root = (settings.s3_prefix.strip("/") + "/" if settings.s3_prefix.strip("/") else "") + "media/"
        filename = f"subtitles_{task_id}_ifc_{revision}.srt"
        pattern = re.escape(root) + r"\d{4}-\d{2}-\d{2}/" + re.escape(task_id + "/" + filename)
        key = uri.path.removeprefix("/")
        if (uri.scheme != "s3" or uri.netloc != settings.s3_bucket or uri.query or uri.fragment
                or not re.fullmatch(pattern, key)):
            raise ValueError("invalid subtitle URI")
    except (TypeError, ValueError) as exc:
        raise ResourceForbidden("字幕不属于当前会话的资源路径。") from exc
    try:
        target = await asyncio.to_thread(
            store.client().generate_presigned_url, "get_object",
            Params={"Bucket": settings.s3_bucket, "Key": key,
                    "ResponseContentType": "application/x-subrip; charset=utf-8",
                    "ResponseContentDisposition": 'attachment; filename="subtitles.srt"'},
            ExpiresIn=300,
        )
        signed = urlsplit(target)
        if signed.scheme != "https" or not signed.netloc or signed.username or signed.password:
            raise ValueError("invalid signed URL")
    except Exception as exc:
        raise ResourceUnavailable("SRT 字幕暂时无法读取。") from exc
    return target


async def final_video_url(
    row: dict, item: dict | None, settings: Settings, store, *, download: bool
):
    """校验成片归属并生成临时播放或下载地址。

    :param row: 会话记录，包含任务标识和已生成的视频结果。
    :param item: 最终成片产物；尚未生成时可为 None。
    :param settings: 项目配置，用于校验 S3 存储桶和资源前缀。
    :param store: 提供 S3 客户端及视频签名地址的存储对象。
    :param download: 是否生成附件下载地址；为 False 时生成播放地址。
    """
    if (
        not item
        or item.get("status") not in {None, "succeeded", "completed"}
        or not item.get("output_uri")
    ):
        raise TaskNotFound("最终成片尚未生成。")
    source, task_id = item["output_uri"], row["task_id"]
    if (
        not isinstance(source, str)
        or not task_id
        or task_id in {".", ".."}
        or any(c in task_id for c in "/\\")
        or any(ord(c) < 32 or ord(c) == 127 for c in source + task_id)
    ):
        raise ResourceForbidden("成片不属于当前会话的资源路径。")
    try:
        uri = urlsplit(source)
        key = uri.path.removeprefix("/")
        prefix = settings.s3_prefix.strip("/")
        root = f"{prefix}/media/" if prefix else "media/"
        filename = f"drama_{task_id}.mp4"
        object_name = filename
        revision = item.get("revision")
        if revision is not None:
            if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision) or item.get("input_digest") != revision:
                raise ValueError("invalid final video revision")
            object_name = filename.removesuffix(".mp4") + "_ifc_" + revision + ".mp4"
        if item.get("mode") == "passthrough" and item.get("clip_count") == 1:
            segment_ids = item.get("segment_ids", [])
            if len(segment_ids) != 1 or not re.fullmatch(
                r"segment_[1-9][0-9]*", segment_ids[0]
            ):
                raise ValueError("invalid passthrough shot")
            video = next(
                (
                    v
                    for v in (row.get("result") or {}).get("video_worker", {}).get("videos", [])
                    if v.get("segment_id") == segment_ids[0]
                ),
                None,
            )
            if not video or video.get("status") != "succeeded" or video.get("s3_url") != source:
                raise ValueError("passthrough does not match the session video")
            object_name = segment_ids[0] + ".mp4"
            video_revision = item.get("video_revision")
            if video_revision is not None:
                if not isinstance(video_revision, str) or not re.fullmatch(r"[0-9a-f]{64}", video_revision):
                    raise ValueError("invalid passthrough revision")
                object_name = segment_ids[0] + "_ifc_" + video_revision + ".mp4"
        pattern = (
            re.escape(root)
            + r"\d{4}-\d{2}-\d{2}/"
            + re.escape(task_id)
            + "/"
            + re.escape(object_name)
        )
        if (
            uri.scheme != "s3"
            or uri.netloc != settings.s3_bucket
            or uri.query
            or uri.fragment
            or not re.fullmatch(pattern, key)
        ):
            raise ValueError("invalid final video URI")
    except ValueError as exc:
        raise ResourceForbidden("成片不属于当前会话的资源路径。") from exc
    try:
        if download:
            # 存储桶、对象键、文件名及下载方式均由服务端确定。
            target = await asyncio.to_thread(
                store.client().generate_presigned_url,
                "get_object",
                Params={
                    "Bucket": settings.s3_bucket,
                    "Key": key,
                    "ResponseContentType": "video/mp4",
                    "ResponseContentDisposition": "attachment; filename=final-video.mp4; filename*=UTF-8''"
                    + quote(filename, safe=""),
                },
                ExpiresIn=300,
            )
        else:
            target = await store.video_playback_url(key)
        signed = urlsplit(target)
        if signed.scheme != "https" or not signed.netloc or signed.username or signed.password:
            raise ValueError("invalid signed URL")
    except Exception as exc:
        raise ResourceUnavailable("S3 成片暂时无法读取。") from exc
    return target
