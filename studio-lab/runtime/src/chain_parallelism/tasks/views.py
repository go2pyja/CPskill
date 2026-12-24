"""控制台轻量视图；完整请求、产物和调用原文由各自详情接口读取。"""

from chain_parallelism.orchestration.review_contract import dialog_view

MODEL_PREVIEW_CHARS = 12_000

REQUEST_FIELDS = ("kind", "step", "workflow_version", "production", "reference_images")
RESULT_FIELDS = (
    "kind", "status", "error", "media_error", "clarification", "last_issues", "failure_kind",
    "status_persisted", "step", "task_attempt", "system_digest", "effective_stop_after", "effective_manager_max_turns", "dialog",
)


def is_text_test(row: dict) -> bool:
    """文本测试属于独立弹窗，不属于最近创作列表。"""
    request = row.get("request") or {}
    return request.get("kind") == "single_step" and request.get("step") == "debug.text"


def compact_event(event: dict) -> dict:
    """保留增量正文与进度元数据，避免 SSE 再次携带整份阶段产物。"""
    hidden = {"artifact", "output", "input", "messages", "request", "response", "result"}
    value = {key: item for key, item in event.items() if key not in hidden}
    if event.get("type") == "artifact":
        # 显式清除不是“大正文”：SSE 必须传递墓碑，防止浏览器回退到旧产物。
        cleared = "artifact" in event and event["artifact"] is None
        value["artifact_available"] = not cleared
        if cleared:
            value["artifact"] = None
    # 让实时页用终稿覆盖或清空预览；长正文仍可在执行记录中完整读取。
    if event.get("type") == "model_output":
        final_text = value.pop("text", None)
        if isinstance(final_text, str):
            value["text_preview"] = final_text[-MODEL_PREVIEW_CHARS:]
            value["text_truncated"] = len(final_text) > MODEL_PREVIEW_CHARS
        value["content_available"] = True
    return value


def summary_view(row: dict) -> dict:
    """白名单投影，也用于尚未持久化的失败通知。"""
    request, result = row.get("request") or {}, row.get("result") or {}
    value = {key: row[key] for key in (
        "id", "task_id", "created_at", "updated_at", "status", "execution_mode",
        "storage_backend", "cloud", "current_stage", "workflow_version", "error_summary",
        "artifact_keys", "event_cursor", "media_counts",
    ) if key in row}
    value["request"] = {key: request[key] for key in REQUEST_FIELDS if key in request}
    value["result"] = {key: result[key] for key in RESULT_FIELDS if key in result}
    if "dialog" in value["result"]:
        value["result"]["dialog"] = dialog_view(value["result"]["dialog"])
    value["events"] = []
    if value.get("status") == "running":
        # 重试可能保留上轮错误；摘要不将它展示成当前正在发生的失败。
        value.pop("error_summary", None)
        for key in ("error", "media_error", "failure_kind", "status_persisted"):
            value["result"].pop(key, None)
        if (result.get("clarification") or {}).get("media_error"):
            value["result"].pop("clarification", None)
        dialog = value["result"].get("dialog") or {}
        if dialog.get("media_failure"):
            for key in ("media_failure", "retry", "message"):
                dialog.pop(key, None)
    return value
