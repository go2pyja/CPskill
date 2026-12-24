"""把历史账本与当前供应商错误转换成面向用户的固定文案，不转发诊断原文。"""

import re


def _failure(code: str, message: str, retryable: bool = False, *, revision: bool = False) -> dict:
    return {"code": code, "message": message, "retryable": retryable, "requires_revision": revision}


def _diagnostic(record: dict) -> tuple[str, str]:
    # 历史图片恢复记录的 error 是重试提示，实际拒绝原因在 original_error。
    provider = record.get("provider_result")
    if not isinstance(provider, dict):
        provider = {}
    text = " ".join(str(value or "") for value in (
        provider.get("code"), provider.get("message"), record.get("error_type"),
        record.get("original_error"), record.get("error"),
    )).casefold()
    status = record.get("business_code") or record.get("http_status")
    if not status:
        match = re.search(r"\b(?:http|business error)\s*:?\s*(\d{3})\b", text)
        status = match.group(1) if match else provider.get("code")
    return text, str(status or "")


def _provider(kind: str, text: str, status: str, retryable: bool) -> dict | None:
    # 同一供应商错误可出现在驼峰式代码、下划线代码或自然语言里。
    normalized = re.sub(r"[\s_.-]+", "", text)
    copyright = "copyright" in text or "版权" in text
    if copyright or any(marker in normalized for marker in (
        "datainspectionfailed", "greennetcheckrejected", "maycontainsensitiveinformation",
        "sensitivecontentdetected", "policyviolation", "contentpolicy", "contentfilter",
        "safetyviolation", "contentmoderationfailed", "moderationblocked",
        "审核未通过", "审核失败", "审核拒绝", "审核不通过", "内容违规", "违规内容", "敏感内容",
    )):
        label = "图片" if kind == "image" else "视频"
        if "input" in text:
            label += "的输入内容"
        elif "output" in text:
            label += "的生成结果"
        reason = "可能涉及版权限制" if copyright else "未通过内容审核"
        code = "copyright_rejected" if copyright else "content_rejected"
        return _failure(f"{kind}_{code}", f"{label}{reason}，请修改提示词或更换参考图。", revision=True)
    if status == "402" or any(marker in normalized for marker in (
        "insufficientbalance", "insufficientquota", "insufficientcredit", "余额不足", "额度不足",
    )):
        return _failure("provider_insufficient_balance", "生成服务余额或额度不足，请联系管理员。")
    if status in {"401", "403"} or any(marker in normalized for marker in (
        "mediaautherror", "unauthorized", "forbidden", "accessdenied", "permissiondenied",
        "invalidapikey", "authenticationfailed", "鉴权失败", "权限不足", "无权限",
    )):
        return _failure("provider_auth_failed", "生成服务鉴权失败或缺少调用权限，请联系管理员。")
    if status == "429" or any(word in normalized for word in ("ratelimit", "toomanyrequests", "限流")):
        return _failure("provider_rate_limited", "生成服务请求频率超限。", retryable)
    if status in {"408", "504"} or any(word in text for word in ("timeout", "timed out", "超时")):
        return _failure("provider_timeout", "等待生成服务响应超时。", retryable)
    if status in {"400", "404", "413", "415", "422"} or any(marker in normalized for marker in (
        "invalidparameter", "invalidrequest", "来源图片内容已改变",
    )):
        return _failure("invalid_media_request", "生成请求未被接受，请检查参数和参考素材。", revision=True)
    if re.fullmatch("5[0-9]{2}", status) or "mediaconnectionerror" in text:
        return _failure("provider_unavailable", "暂时无法连接生成服务或服务异常。", retryable)
    return None


def _storage_error(text: str) -> bool:
    return any(word in text for word in ("storageerror", "s3uploaderror", "存储失败"))


def explicit_rejection(reason: dict) -> bool:
    """原输入或服务配置未改变时，不应重复提交的明确拒绝。"""
    return reason["requires_revision"] or reason["code"] in {
        "provider_auth_failed", "provider_insufficient_balance",
    }


def image_failure(record: dict) -> dict:
    """解析 failure_*，重试资格由实际提交和账本状态决定。"""
    text, status = _diagnostic(record)
    state = record.get("submission_status")
    blocked = record.get("retry_block_reason")
    # 自动重试耗尽后，即使历史 retryable 为真，审阅的“继续”也不能再付费提交。
    retryable = not blocked and (state == "not_submitted" or record.get("automatic_retry_pending") is True)
    if _storage_error(text):
        return _failure("storage_failed", "图片保存失败，请联系管理员检查存储服务。", retryable)
    if record.get("image_phase") == "download" or "图片下载失败" in text:
        return _failure("image_download_failed", "图片下载失败，请先核对原生成结果。")
    if "图片提交已登记" in text:
        return _failure("submission_unknown", "图片提交已登记，请先核对原提交结果。")
    reason = _provider("image", text, status, retryable)
    if reason:
        if blocked == "retry_exhausted":
            reason["message"] += "已达到自动重试次数上限。"
        return reason
    if state in {"submitting", "unknown"} or blocked in {"submission_unresolved", "confirmation_required"}:
        return _failure("submission_unknown", "无法确认图片是否已生成，请先核对原提交结果。")
    return _failure("image_generation_failed", "图片生成失败。", retryable)


def video_failure(record: dict) -> dict:
    """区分重新提交、查询原任务、核对回执和仅重新归档。"""
    text, status = _diagnostic(record)
    state = record.get("status")
    if state == "succeeded":
        if _storage_error(text):
            return _failure("storage_failed", "视频已生成，但保存失败，可重新归档原视频。", True)
        return _failure("video_download_failed", "原视频下载或文件校验失败，可重新归档原视频。", True)
    if state == "skipped":
        return _failure("invalid_media_request", "分镜请求未就绪，请检查分镜和参考素材。", revision=True)
    if state == "preparation_failed":
        return _failure("video_generation_failed", "视频参考图准备失败，修复后可重新提交。", True)
    if state == "cancelled":
        return _failure("video_generation_failed", "视频任务已取消，请检查制作计划。", revision=True)
    polling = state in {"pending", "running", "submitted", "unknown", "submitting"}
    retryable = bool(record.get("task_id")) if polling else state == "failed"
    reason = _provider("video", text, status, retryable)
    if state in {"unknown", "submitting"} and not record.get("task_id"):
        if reason and explicit_rejection(reason):
            return reason
        if record.get("callback_id"):
            return _failure("submission_unknown", "无法确认视频是否已提交，可继续核对原回执。", True)
        return _failure("submission_unknown", "无法确认视频是否已提交，请人工核对原提交结果。")
    if not reason:
        if polling:
            reason = _failure("video_poll_failed", "暂未取得视频任务结果。", retryable)
        else:
            reason = _failure("video_generation_failed", "视频生成失败。", retryable)
    if reason["retryable"]:
        reason["message"] += "可继续查询原任务，无需重新生成。" if polling else "重新提交可能产生费用。"
    return reason
