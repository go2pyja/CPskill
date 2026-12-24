"""章节进度问答只使用已保存的会话、检查点和媒体回执。"""

import re

from chain_parallelism.orchestration.clarification import question_issues

PHASE_NAMES = {
    "story": "剧本", "estimate": "时长估算", "layout": "场景布局", "director": "导演分镜",
    "assets": "资产设计", "photography": "摄影方案", "frames": "分段首帧", "videos": "分段视频",
    "delivery": "成片交付", "preview": "导演分镜", "plan": "制作计划", "images": "参考图片",
    "video_plan": "视频图文方案", "character_image_plan": "角色图设计", "character_image": "角色参考图",
    "image_generation": "图片生成", "video_generation": "视频生成",
}
_STATES = {
    "running": "运行中", "awaiting_input": "待审阅", "completed": "已完成", "error": "执行失败",
    "failed": "执行失败", "partial": "部分完成", "blocked": "执行受阻", "pending": "待开始",
    "cancelled": "已取消", "interrupted": "已中断",
}
_PROGRESS_QUERY = re.compile(
    r"(?:/progress|progress|status|what(?:'s| is) the (?:status|progress)|how(?:'s| is) it going|"
    r"(?:请问|请|看看|查看|查一下|查询|问一下)?(?:现在|目前|当前)?(?:本章|本集|任务|制作|生成|视频|整体)?"
    r"(?:进度(?:如何|怎么样|怎样|到哪(?:里|一步)?了?|是什么|多少|呢)?|状态(?:如何|怎么样|是什么|呢)?|"
    r"到哪(?:里|儿|一步|个阶段)?了|做到哪(?:里|儿|一步)?了|进行到哪(?:里|儿|一步)?了|"
    r"进展(?:怎么样|如何|怎样|到哪了)|(?:是)?怎么回事(?:了|呢)?|什么情况(?:了|呢)?|好了吗|完成了吗|做完了吗|还在(?:跑|做|生成|制作)吗|有进展吗|"
    r"还有(?:几|多少)段(?:视频)?(?:没(?:回来|完成|返回)|(?:在)?等回调)|"
    r"(?:已经|已)?完成了(?:几|多少)段|哪些段(?:完成|失败)了|(?:在)?等我(?:确认|审阅)什么|"
    r"需要我(?:确认|审阅)什么|做到第几步了))", re.I)


def progress_query(text):
    """仅整句的状态查询走快捷通道；含修改要求或“为什么”的问题仍交还对话。"""
    value = re.sub(r"\s+", " ", text.strip()).rstrip("。！？?!… .").strip()
    segment = re.fullmatch(r"(?:第\s*([1-9]\d*)\s*段|segment_([1-9]\d*))[的\s]*(.*)", value, re.I)
    if segment and _PROGRESS_QUERY.fullmatch(segment[3]):
        return f"segment_{segment[1] or segment[2]}"
    return "all" if _PROGRESS_QUERY.fullmatch(value) else None


def video_label(record, production):
    status = record.get("status")
    if status == "succeeded":
        if record.get("error"):
            return "归档失败"
        if record.get("s3_url") or (production.get("video_generation") or {}).get("archive_to_s3") is False:
            return "已完成"
        return "已生成，尚无归档回执"
    if status in {"submitted", "running", "pending"} and record.get("task_id"):
        callback = record.get("uses_callback") or record.get("callback_id") or (
            production.get("video") or {}).get("provider") in {"veyra-pro", "veyra-pro-direct"}
        return "已提交，等待回调" if callback else "已提交，等待结果"
    return {"failed": "生成失败", "preparation_failed": "准备失败", "cancelled": "已取消",
            "submitting": "提交中", "pending": "待查询", "unknown": "提交结果待核对",
            "skipped": "已跳过"}.get(status, "尚无可确认的结果")


def video_error_text(record):
    """运行中只有单段回执，给对话的原因同样使用安全分类。"""
    if not record.get("error") and record.get("status") not in {"failed", "preparation_failed"}:
        return ""
    from chain_parallelism.media_failure import video_failure

    return video_failure(record)["message"]


def receipt_index(artifacts, events):
    """以当前清单为基线，后来发布的有效回执覆盖同段的旧记录。"""
    def manifest_rows(value):
        return {sid: row["result"] for sid, row in (value.get("segments") or {}).items() if row.get("result")}

    manifest = artifacts.get("render_manifest")
    videos = manifest_rows(manifest) if manifest is not None else {
        row["segment_id"]: row for row in (artifacts.get("video_worker") or {}).get("videos", [])}
    for event in events:
        if event.get("type") == "video_update":
            video = event.get("video") or {}
            if video.get("segment_id"):
                videos[video["segment_id"]] = video
        elif event.get("type") == "artifact":
            key, value = event.get("step", ""), event.get("artifact")
            if key == "render_manifest":
                videos = manifest_rows(value or {})
            elif key == "video_worker":
                videos = {row["segment_id"]: row for row in (value or {}).get("videos", [])}
            elif key.startswith("video_segment_") and value is None:
                videos.pop(key.removeprefix("video_"), None)
    return videos


def progress_text(row, dialog, videos, target="all", groups=None, *, questions=None):
    result = row.get("result") or {}
    review = (result.get("clarification") or {}) if row.get("status") == "awaiting_input" else {}
    failure = {}
    if row.get("status") in {"error", "failed", "partial", "awaiting_input"}:
        failure = review.get("media_error") or result.get("media_error") or {}
    status = _STATES.get(row.get("status"), "尚无状态记录")
    if row.get("status") == "awaiting_input" and (failure or review.get("retry")):
        status = "本阶段未完成，等待处理"
    elif review.get("kind") == "intake_clarification":
        status = "等待补充信息"
        if questions is None:
            questions = [issue["question"] for issue in question_issues(review.get("issues") or [])]
    elif review.get("reply_only") or review.get("character_image_id"):
        status = "等待下一条创作要求"
    phase = failure.get("stage") or review.get("stage") or dialog.get("phase") or row.get("current_stage")
    heading = f"任务{status}" + (f"。最近记录的阶段为{PHASE_NAMES.get(phase, phase)}。" if phase else "。")
    if questions:
        heading += "\n" + "\n".join(questions)
    if status == "待审阅" and review.get("kind") == "chapter_review":
        heading += "当前待审阅：" + PHASE_NAMES.get(phase, phase or "本轮产物") + "。"
    elif row.get("status") == "running":
        heading += "当前没有待确认的审阅。"
    production = (row.get("request") or {}).get("production") or {}
    labels = {sid: video_label(video, production) for sid, video in videos.items()}
    failed_items = failure.get("failed_items") or []
    if failure.get("stage") == "videos":
        # 重做失败时，检查点可能只保留了同一段的上个成功版本。
        for item in failed_items:
            sid = item["id"]
            video = videos.get(sid)
            if not video or (video.get("status") == "succeeded" and not video.get("error")):
                labels[sid] = "未完成"
    if target != "all":
        reason = next((item["message"] for item in failed_items if item.get("id") == target), "")
        # 父阶段存储失败时可能没有媒体摘要，仍可从该段回执提取脱敏原因。
        if not reason and row.get("status") in {"running", "error", "failed", "interrupted"}:
            reason = video_error_text(videos.get(target) or {})
        label = labels.get(target, "尚无视频回执。")
        return heading + f"\n{target}：" + label + (f"\n{reason}" if reason else "")
    if failure.get("message"):
        heading += "\n" + failure["message"]
        if failure.get("code") == "media_partial_failure":
            heading += "".join(f"\n{item['id']}：{item['message']}" for item in failed_items)
        if not labels:
            return heading
    by_status = {}
    for sid, label in labels.items():
        by_status.setdefault(label, []).append(sid)
    planned = {g["segment_id"] for g in (groups or {}).get("groups", []) if g.get("segment_id")}
    if planned:
        heading += f"\n计划共 {len(planned)} 段，其中 {len(planned - labels.keys())} 段尚无视频回执。"
    if by_status:
        statuses = [f"{label} {len(ids)} 段（{'、'.join(ids)}）" for label, ids in by_status.items()]
        return heading + "\n分段视频回执：" + "，".join(statuses) + "。"
    return heading + "\n尚无分段视频回执。"
