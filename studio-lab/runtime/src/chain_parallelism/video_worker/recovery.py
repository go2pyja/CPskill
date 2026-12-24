"""按供应商的提交与交付结果选择恢复动作，兼容旧账本。"""

from chain_parallelism.media_failure import explicit_rejection, video_failure

_POLICY_CODES = {"video_content_rejected", "video_copyright_rejected"}


def policy_rejection(record: dict, *, legacy=False) -> bool:
    if legacy:
        # Only used to reconstruct an already-issued review revision on checkpoint replay.
        provider = record.get("provider_result") or {}
        text = " ".join(str(value or "") for value in
                        (provider.get("code"), provider.get("message"), record.get("error"))).casefold()
        return record.get("status") == "failed" and any(marker in text for marker in (
            "datainspectionfailed", "green net check rejected", "content_policy_violation",
            "input_data_may_contain_sensitive_information",
        ))
    return record.get("status") == "failed" and video_failure(record)["code"] in _POLICY_CODES


def video_recovery_notice(segments: dict, *, legacy=False) -> dict:
    """从当前版本清单推导可恢复的分段；成功素材及审核拒绝不产生原样重投。"""
    categories = {}
    for segment, entry in segments.items():
        result = entry.get("result") or {}
        status = result.get("status")
        if status == "succeeded" and not result.get("error"):
            continue
        reason = video_failure(result)
        policy = policy_rejection(result, legacy=True) if legacy else reason["code"] in _POLICY_CODES
        if status == "cancelled":
            action = "修改计划或明确要求重新生成"
        elif policy:
            action = "修改提示词后重新审阅"
        elif not legacy and explicit_rejection(reason):
            action = "修改生成参数或参考素材后重新审阅" if reason["requires_revision"] else "联系管理员检查生成服务"
        elif (status == "unknown" and not result.get("task_id")) or (
                not legacy and reason["code"] == "submission_unknown"):
            action = "核对原提交回执" if result.get("callback_id") else "人工核对提交结果"
        elif status == "succeeded" and result.get("error") and not result.get("s3_url"):
            action = "重新归档原视频"
        elif result.get("task_id") and (status in {"submitted", "running", "pending"}
                                         or not legacy and status in {"unknown", "submitting"}):
            action = "继续查询原任务"
        elif status == "failed":
            action = "重新提交失败视频（可能产生费用）"
        elif not legacy and status == "preparation_failed":
            action = "修复参考图后重新提交"
        else:
            continue
        categories.setdefault(action, []).append(segment.removeprefix("segment_"))
    return categories
