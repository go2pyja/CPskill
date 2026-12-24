"""按当前版本读取视频作业与回调。此处不执行 worker，不签名、不写入。"""

import logging
from dataclasses import dataclass

from chain_parallelism.api_services.video import VeyraStrategy
from chain_parallelism.api_services.video_callbacks import VideoCallbackInbox
from chain_parallelism.api_services.video_routes import VideoCatalog
from chain_parallelism.media_failure import video_failure
from chain_parallelism.tasks.errors import ResourceForbidden
from chain_parallelism.tasks.media import archived_segment_key
from chain_parallelism.video_worker.schema import VideoResult

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VideoPlan:
    sid: str
    revision: str
    request_digest: str
    segment: dict
    provider: str

    def matches(self, receipt):
        return (isinstance(receipt, dict) and receipt.get("segment_id") == self.sid
                and receipt.get("request_digest") == self.request_digest
                and type(receipt.get("submission_attempt", 1)) is int
                and receipt.get("submission_attempt", 1) >= 1)


async def _journal(store, base, plan):
    """仅沿连续的失败尝试追到末条。不可跳过缺口猜测已提交的次数。"""
    key, previous = base, None
    for attempt in range(1, 65):
        saved = await store.get_json(key)
        if saved is None:
            return previous
        if not plan.matches(saved) or saved.get("submission_attempt", 1) != attempt:
            raise ValueError("视频账本与当前输入或尝试次数不符")
        previous = VideoResult.model_validate(saved).model_dump()
        provider_id = (previous.get("provider_result") or {}).get("task_id")
        if provider_id and provider_id != previous["task_id"]:
            raise ValueError("视频账本与供应商任务编号不一致")
        if previous["status"] != "failed":
            return previous
        key = f"{base.removesuffix('.json')}/attempt_{attempt + 1}.json"
    raise ValueError("视频尝试链过长，无法确认最后一次提交")


async def _terminal(service, plan, item):
    """VP 的 get 仅读归属目录内的回执。仅使用已匹配的提交 ID，不猜测回调归属。"""
    call = VideoCatalog.get(plan.provider)
    if not call.paths.uses_callback:
        return item
    call.callback_id = item.get("callback_id", "")
    inbox = VideoCallbackInbox(service.store, base_url="", video_host=service.settings.video_host)
    reader = VeyraStrategy(None, timeout=0, inbox=inbox)
    if not item.get("task_id"):
        # 提交后的账本写入可能失败，VP 的不可变 submission/result 仍可证明受理。
        bid = await reader.recover(call)
        if not bid:
            return item
        item = {**item, "task_id": bid, "status": "pending"}
    result = await reader.get(call, item["task_id"])
    status = {"SUCCEEDED": "succeeded", "FAILED": "failed", "CANCELED": "cancelled"}.get(result.task_status)
    if not status:
        return item
    return {**item, "status": status, "error": result.message or "",
            "provider_result": result.model_dump(exclude={"video_url"}), "s3_url": ""}


def _choose(candidates):
    """同一次提交才可以用较新的终态补全旧记录。矛盾的终态或身份必须人工核对。"""
    attempt = max(item.get("submission_attempt", 1) for item in candidates)
    items = [item for item in candidates if item.get("submission_attempt", 1) == attempt]
    for field in ("task_id", "callback_id"):
        if len({v[field] for v in items if v.get(field)}) > 1:
            return None
    terminal = {v["status"] for v in items if v.get("status") in {"succeeded", "failed", "cancelled"}}
    if len(terminal) > 1:
        return None
    return max(reversed(items), key=lambda r: (r.get("status") in terminal, bool(r.get("s3_url")),
                                               bool(r.get("task_id")), bool(r.get("callback_id"))))


async def resolve_segment(service, task_id, plan, candidates):
    """返回该段可核实的结果、恢复动作及允许重提的唯一作业键。"""
    journal = None
    try:
        base = service.store.video_job_key(task_id, f"{plan.sid}_ifc_{plan.revision}")
        journal = await _journal(service.store, base, plan)
    except ValueError:
        # 身份冲突不同于暂时读不到，不能把旧批次副本当成本次结果。
        return None, "unknown", None
    except Exception as exc:
        # 账本不可读时仍能展示独立的本轮回执，但不能授权生成。
        logger.warning("读取视频账本失败 task=%s segment=%s error=%s", task_id, plan.sid, type(exc).__name__)
    if journal:
        candidates.append(journal)
    item = _choose(candidates) if candidates else None
    if not item:
        return None, "unknown", None
    same_attempt = journal and journal["submission_attempt"] == item.get("submission_attempt", 1)
    if item.get("status") == "succeeded":
        if item.get("s3_url") and not item.get("error"):
            try:
                archived_segment_key(task_id, plan.sid, item["s3_url"], plan.revision, service.settings)
            except (ResourceForbidden, AttributeError):
                return None, "unknown", None
            return item, "reusable", None
        return {**item, "s3_url": ""}, "pending" if same_attempt and item.get("video_url") else "unknown", None
    if item.get("status") in {"pending", "running", "submitted", "submitting", "unknown"}:
        try:
            item = await _terminal(service, plan, item)
        except Exception as exc:
            logger.warning("核对视频回调失败 task=%s segment=%s error=%s", task_id, plan.sid, type(exc).__name__)
            return item, "unknown", None
        resumable = same_attempt and item.get("task_id") and (journal.get("task_id") or journal.get("callback_id"))
        return item, "pending" if resumable else "unknown", None
    if (same_attempt and journal["status"] == "failed" and item["status"] == "failed" and journal["task_id"]
            and video_failure(journal)["retryable"]):
        return item, "resubmit", base
    return item, "unknown", None
