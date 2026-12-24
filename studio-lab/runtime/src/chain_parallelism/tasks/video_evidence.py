"""失败节点可能未提交检查点。把本轮的只读回执投影给进度、对话、下载和重试预览。"""

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

from chain_parallelism.creative.episode_v2_media import DIRECT, _video_job
from chain_parallelism.media_worker.identity import digest
from chain_parallelism.orchestration.chapter_status import video_error_text
from chain_parallelism.tasks.video_receipts import VideoPlan, resolve_segment
from chain_parallelism.video_worker.contracts import VideoSegment
from chain_parallelism.video_worker.nodes import video_request_digest

logger = logging.getLogger(__name__)


@dataclass
class VideoEvidence:
    """同一批回执的不同用途。只有明确绑定本轮尝试的 _grants 可供付费重提。"""

    snapshot: dict
    entries: dict = field(default_factory=dict)
    _actions: dict = field(default_factory=dict)
    _grants: dict = field(default_factory=dict)
    _unversioned: dict = field(default_factory=dict)
    _video_stage: bool = False

    @property
    def videos(self) -> dict[str, dict]:
        return self._unversioned or {sid: entry["result"] for sid, entry in self.entries.items() if entry.get("result")}

    def retry_summary(self) -> dict[str, list[str]] | None:
        if not self._video_stage:
            return None
        return {action: [sid for sid, kind in self._actions.items() if kind == action]
                for action in ("reusable", "pending", "resubmit", "unknown")}

    def allowed_submissions(self) -> dict[str, tuple[str, int]]:
        return dict(self._grants)

    def current_result(self, result: dict) -> dict:
        """迟到的同版成功回执可解除旧阻断。原始结算和历史通知保留在库中。"""
        failure = result.get("media_error") or {}
        if failure.get("stage") != "videos":
            return result
        resolved = {sid for sid, video in self.videos.items()
                    if self._actions.get(sid) in {"reusable", "pending"}
                    and video.get("status") == "succeeded" and not video.get("error")}
        items = failure.get("failed_items") or []
        remaining = [item for item in items if item["id"] not in resolved]
        if len(remaining) == len(items):
            return result
        # 旧通知可能建议重投已成功的视频，其文本和授权意图都不能带入新一轮。
        current = {**result, "media_notice": None, "media_error": None}
        if not remaining:
            return {**current, "resolved_video_failure": True}
        current["media_error"] = {
            **failure, "code": "media_partial_failure", "failed_items": remaining,
            "failed": len(remaining), "succeeded": failure["total"] - len(remaining),
            "message": f"已有分段收到迟到的成功回执，仍有 {len(remaining)} 段未完成。",
            "retryable": all(item["retryable"] for item in remaining),
            "requires_revision": any(item.get("requires_revision") for item in remaining),
        }
        return current

    @property
    def seal(self) -> str:
        # 签名 URL 的过期或换签不能改变确认令牌，付款身份和实际处置改变时必须重新确认。
        keys = ("request_digest", "task_id", "callback_id", "submission_attempt", "status")
        return digest({"actions": self._actions, "grants": self._grants, "segments": {
            sid: [entry.get("input_digest"), *[(entry.get("result") or {}).get(k) for k in keys]]
            for sid, entry in self.entries.items()}})


def _recent(value, since):
    if not value or not since:
        return False
    try:
        # SQLite 回放丢失时区；生产时间及离线测试时间均以 UTC 保存。
        dates = [datetime.fromisoformat(str(stamp)) for stamp in (value, since)]
        current, boundary = [d if d.tzinfo else d.replace(tzinfo=UTC) for d in dates]
        return current >= boundary
    except (TypeError, ValueError):
        return False


async def _events(history, session_id, since):
    """从最近执行起点或检查点开始。清除事件阻止已撤回的旧视频借账本重新出现。"""
    if not since:
        return []
    events, before = [], None
    while True:
        page = await history.events(session_id, limit=64, before=before, reverse=True)
        for event in page:
            if (not _recent(event.get("time"), since)
                    or event.get("type") in {"started", "retry_requested", "continue_requested"}):
                return events
            if event.get("type") == "video_update" or (
                event.get("type") == "artifact" and "artifact" in event
                and (event.get("step") == "render_manifest" or event.get("step", "").startswith("video_segment_"))
            ):
                events.append(event)
            if event.get("type") == "artifact" and event.get("step") == "render_manifest" and "artifact" in event:
                return events
        if len(page) < 64 or before == page[-1]["id"]:
            return events
        before = page[-1]["id"]


@dataclass
class _Supplements:
    """按同一检查点截取补充来源。缺少任何一路时，不据此批准新的付费尝试。"""

    manifest: dict | None = None
    updates: dict = field(default_factory=dict)
    cleared: set[str] = field(default_factory=set)
    children: dict = field(default_factory=dict)
    complete: bool = True


async def _supplements(service, session_id, task_id, since) -> _Supplements:
    data = _Supplements()
    try:
        events = await _events(service.history, session_id, since)
    except Exception as exc:
        logger.warning("读取视频事件失败 task=%s error=%s", task_id, type(exc).__name__)
        events, data.complete = [], False
    try:
        repo = getattr(getattr(service, "persistence", None), "repository", None)
        rows = await repo.video_evidence_rows(task_id) if repo else []
        data.children = {r["unit_key"]: r for r in rows if _recent(r.get("started_at"), since)}
    except Exception as exc:
        logger.warning("读取视频子阶段失败 task=%s error=%s", task_id, type(exc).__name__)
        data.complete = False
    for event in reversed(events):
        step, value = event.get("step", ""), event.get("artifact")
        if event.get("type") == "video_update":
            video = event.get("video") or {}
            sid = video.get("segment_id")
            data.updates[sid] = video
            data.cleared.discard(sid)
        elif step == "render_manifest":
            data.manifest = value or {}
        elif step.startswith("video_segment_") and value is None:
            sid = step.removeprefix("video_")
            data.updates.pop(sid, None)
            data.cleared.add(sid)
    return data


def _plan(state, group, manifest):
    sid = group["segment_id"]
    request = state["request"]
    production = request.get("production") or {}
    if production.get("review_workflow") == "episode_v2" or manifest.get("workflow") == "episode_v2":
        # 此摘要还绑定首帧、引用资产和主动重做轮次。仅请求体相同不能证明是同一版。
        shot, revision, _ = _video_job(state, group)
        provider = DIRECT
    else:
        entry = manifest["segments"][sid]
        revision = entry["input_digest"]
        if not entry.get("spec_digest") or not re.fullmatch("[a-f0-9]{64}", revision) or (
                manifest.get("segment_versions") or {}).get(sid) != entry.get("spec_digest"):
            raise ValueError("分段和定稿版本不一致")
        shot = VideoSegment.model_validate(entry["segment"])
        provider = (production.get("video") or {}).get("provider", "wan")
    if shot.segment_id != sid:
        raise ValueError("分段编号不一致")
    fingerprint = video_request_digest(shot, provider, request.get("output_language", "zh-Hans"))
    return VideoPlan(sid, revision, fingerprint, shot.model_dump(), provider)


def _candidates(plan, manifest, update, child):
    sid = plan.sid
    entry = (manifest.get("segments") or {}).get(sid) or {}
    records = []
    if entry.get("input_digest") == plan.revision:
        records.append(entry.get("result"))
    if child:
        job = (child.get("input_state") or {}).get("video_job") or {}
        if job.get("provider") == plan.provider and job.get("segment") == plan.segment:
            records.append(((child.get("output_update") or {}).get("artifacts") or {}).get("video_" + sid))
    records.append(update)
    return [record for record in records if plan.matches(record)]


def _chat_snapshot(state, manifest, view):
    """仅用于聊天。绝不把签名地址、原始供应商响应或回调身份放进工具返回值。"""
    artifacts = {k: v for k, v in state["artifacts"].items() if not k.startswith("video_segment_")}
    rows = {}
    for sid, raw in view.videos.items():
        entry = view.entries.get(sid, {})
        item = {k: raw[k] for k in ("segment_id", "status", "submission_attempt", "duration_seconds",
                                    "shot_ids", "scene_ids") if raw.get(k)}
        if view._actions.get(sid) == "reusable":
            item["s3_url"] = raw["s3_url"]
        if message := video_error_text(raw):
            item["error"] = message
        rows[sid] = {**entry, "result": item}
    if view._video_stage:
        manifest = {**manifest, "concat": None}
        artifacts.update(video_concat=None, subtitles=None)
    artifacts["render_manifest"] = {**manifest, "segments": rows,
                                    "segment_versions": {k: v.get("input_digest") for k, v in view.entries.items()}}
    artifacts["video_worker"] = {"videos": [e["result"] for e in rows.values()], "total": len(view._actions)}
    return {**state, "artifacts": artifacts}


async def video_evidence(service, session_id, row, saved) -> VideoEvidence:
    """按段隔离证据缺失。失败复核不是执行入口，未知状态绝不生成新的付费授权。"""
    result = row.get("result") or {}
    state = dict(saved.values or {})
    state.setdefault("request", row.get("request") or {})
    state["artifacts"] = dict(state.get("artifacts") or {})
    a = state["artifacts"]
    failure = result.get("media_error") or {}
    phase = failure.get("stage") or (state.get("dialog") or {}).get("phase") or row.get("current_stage")
    view = VideoEvidence(state, _video_stage=phase in {"video_worker", "video_generation", "videos"})
    task_id = row["task_id"]
    manifest = result.get("render_manifest", a.get("render_manifest")) or {}
    groups = (a.get("video_groups") or result.get("video_groups") or {}).get("groups") or []
    if not (view._video_stage or manifest.get("segments") or a.get("video_worker") or result.get("video_worker")):
        return view
    extra = await _supplements(service, session_id, task_id, getattr(saved, "created_at", None))
    if extra.manifest is not None:
        # 新清单未列出的旧版产物与显式清除同义。清单之后的新回执可以重新建立可见性。
        removed = (manifest.get("segments") or {}).keys() - (extra.manifest.get("segments") or {}).keys()
        extra.cleared.update(removed - extra.updates.keys())
        manifest = extra.manifest
    if (failure.get("stage") == "videos" and not groups and not manifest
            and (result.get("video_worker") or {}).get("videos")):
        # 旧版结算只有本次批次回执。仅供说明，不能据此签名下载、复用或新建付费尝试。
        view._unversioned = {v["segment_id"]: v for v in result["video_worker"]["videos"]
                             if re.fullmatch(r"segment_[1-9][0-9]*", v.get("segment_id") or "")
                             and v["segment_id"] not in extra.cleared}
        view._actions = dict.fromkeys(view._unversioned, "unknown")
        view.snapshot = _chat_snapshot(state, {}, view)
        return view
    if not groups:
        ids = (list(manifest.get("segment_versions") or manifest.get("segments") or {})
               or [v["id"] for v in failure.get("failed_items", [])])
        groups = [{"segment_id": sid} for sid in ids]
    targets = (state.get("dialog") or {}).get("targets")
    limit = asyncio.Semaphore(5)

    async def resolve(group):
        sid = group["segment_id"]
        entry = {}
        if sid in extra.cleared or state["request"].get("task_id", task_id) != task_id:
            return entry, "unknown", None
        try:
            plan = _plan(state, group, manifest)
            entry = {"input_digest": plan.revision, "segment": plan.segment}
            records = _candidates(plan, manifest, extra.updates.get(sid), extra.children.get(sid))
            async with limit:
                video, action, base = await resolve_segment(service, task_id, plan, records)
            if video:
                entry["result"] = video
            # 子节点和事件可能握有较新的受理回执。读取异常不妨碍展示，但禁止据此确认新一轮付款。
            if base and (not extra.complete or not view._video_stage or (targets and sid not in targets)):
                return entry, "unknown", None
            return entry, action, base
        except Exception as exc:
            # 按段隔离损坏的历史数据，日志中不写入原始异常、提示词或签名地址。
            logger.warning("核对视频回执失败 task=%s segment=%s error=%s", task_id, sid, type(exc).__name__)
            return entry, "unknown", None

    groups = [g for g in groups if re.fullmatch(r"segment_[1-9][0-9]*", g.get("segment_id") or "")]
    resolved = await asyncio.gather(*(resolve(group) for group in groups))
    for group, (entry, action, base) in zip(groups, resolved, strict=True):
        sid = group["segment_id"]
        view.entries[sid] = entry
        view._actions[sid] = action
        if base:
            item = entry["result"]
            view._grants[base] = (item["request_digest"], item["submission_attempt"] + 1)
    view.snapshot = _chat_snapshot(state, manifest, view)
    return view
