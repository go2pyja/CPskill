"""Bounded video jobs with durable claims and resumable provider strategies."""

import asyncio
import hashlib
import json
import time
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime
from langgraph.types import StreamWriter

from chain_parallelism.api_services.errors import MediaBusinessError, MediaHTTPError
from chain_parallelism.api_services.video_assets import (
    InvalidVideoError,
    VideoDownloadError,
    archive_video,
)
from chain_parallelism.api_services.video_callback_core import video_url
from chain_parallelism.api_services.video_routes import VideoCatalog
from chain_parallelism.execution import UnitFailed
from chain_parallelism.infrastructure.s3 import S3DownloadError, S3UploadError
from chain_parallelism.infrastructure.storage import StorageError, put_required_json
from chain_parallelism.llm_gateway.structured import emit_event
from chain_parallelism.media_failure import video_failure
from chain_parallelism.video_worker.contracts import VideoSegment
from chain_parallelism.video_worker.references import prepare_video_request, redact_url_queries
from chain_parallelism.video_worker.schema import VideoResult
from chain_parallelism.video_worker.state import VideoState
from chain_parallelism.video_worker.submission_guard import (
    VideoSubmissionBlocked,
    require_video_submission,
)

FAILED = {"failed", "error", "fail"}
CANCELLED = {"canceled", "cancelled"}


def _provider_language(dialog_language: str | None) -> str:
    return {
        "zh-Hans": "Chinese",
        "zh-Hant": "Chinese",
        "en": "English",
        "ja": "Japanese",
    }.get(dialog_language, "Chinese")


def video_request_digest(shot: VideoSegment, provider: str, dialog_language: str | None) -> str:
    """从原始语言代码和未签名请求计算摘要，保持与历史账本一致。"""
    payload = shot.video_request.to_payload() if shot.video_request else None
    if provider != "wan" and shot.video_request:
        payload = {
            "provider": provider,
            "request": payload,
            "dialog_language": _provider_language(dialog_language),
        }
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


async def generate_video(
    state: VideoState,
    runtime: Runtime[Any],
    writer: StreamWriter,
    config: RunnableConfig,
) -> dict:
    """读取 state 中的 video_job，按供应商协议提交或恢复分段视频，并返回产物增量。

    提交前占用持久化账本；已知任务 ID 继续查询和归档，结果不明时禁止自动重复付费提交。
    执行过程更新账本与进度事件，归档失败仍保留远端结果，供后续恢复继续使用。
    """
    deps = runtime.context
    worker = deps.video_worker
    store = deps.reporter.store
    shot = VideoSegment.model_validate(state["video_job"]["segment"])
    provider = state["video_job"].get("provider", "wan")
    dialog_language = state["video_job"].get("dialog_language")
    call = VideoCatalog.get(provider)
    call.dialog_language = _provider_language(dialog_language)
    digest = video_request_digest(shot, provider, dialog_language)
    record = VideoResult(
        segment_id=shot.segment_id,
        shot_ids=shot.shot_ids,
        scene_ids=shot.scene_ids,
        duration_seconds=shot.duration,
        request_digest=digest,
        status="submitting",
    )
    job_key = store.video_job_key(deps.task_id, shot.segment_id)
    key = job_key
    strict = getattr(deps.reporter, "strict_artifacts", False)

    def emit() -> None:
        """发送当前视频记录，向上层保留任务 ID、状态及可恢复的远端结果。"""
        emit_event(
            writer,
            config,
            {
                "type": "video_update",
                "stage": "video_worker",
                "step": f"video_worker.{shot.segment_id}",
                "video": record.model_dump(),
            },
        )

    async def save() -> None:
        """保存当前视频账本并发送状态；严格模式传播存储失败，仍通过事件保留已知任务 ID。"""
        if strict:
            try:
                await put_required_json(store, key, record.model_dump())
            finally:
                emit()  # 已知远端 ID 仍可用于诊断；失败不作为成功 state 返回。
            return
        # Once we know the paid task ID, retain it in the UI/state even if S3
        # temporarily fails. The earlier claim still prevents resubmission.
        try:
            ok = await store.put_json(key, record.model_dump())
        except Exception:
            ok = False
        warning = "视频任务记录未保存到 S3；本地仍保留已知任务 ID。"
        if not ok and warning not in record.warnings:
            record.warnings.append(warning)
        emit()

    async def run() -> None:
        """校验请求与历史账本后恢复已有任务，或占用新尝试再提交，随后查询结果并归档。"""
        nonlocal record, key
        if shot.video_request is None:
            record.status = "skipped"
            record.error = "分镜请求未就绪：" + "；".join(shot.issues)
            emit()
            return
        previous = state["video_job"].get("previous")
        saved = await store.get_json(key)
        # 每次用户恢复最多新建一个提交尝试；已有尝试链只读，不覆盖终止日志。
        attempt = 1
        base_key = job_key.removesuffix(".json")
        while saved and saved.get("status") == "failed":
            if saved.get("request_digest") != digest:
                raise ValueError("失败任务输入改变，不允许重投")
            attempt += 1
            key = f"{base_key}/attempt_{attempt}.json"
            following = await store.get_json(key)
            # 先追到最后一份真实账本。审核、鉴权或参数等明确拒绝均不原样重投。
            if not following and not video_failure(saved)["retryable"]:
                record = VideoResult.model_validate(saved)
                emit()
                return
            saved = following
        record.submission_attempt = attempt
        if attempt > 1 and previous and previous.get("submission_attempt", 1) < attempt:
            previous = None
        prepared = None
        if not saved:
            # Local checkpoints/events may outlive an accidentally removed S3
            # journal. A known outcome must never become a fresh paid POST.
            local = VideoResult.model_validate(previous) if previous else None
            if local and (local.request_digest != digest or local.segment_id != shot.segment_id):
                raise ValueError("本地视频记录与当前分镜请求不一致；禁止重新提交。")
            if local and local.status == "preparation_failed" and not local.task_id:
                # This status is emitted only before the reservation and POST.
                # A persisted journal still takes precedence over local history.
                local = None
            if local is None:
                # 新尝试先核对授权，避免提前签名、占用账本或登记回调。
                require_video_submission(job_key, digest, attempt)
                try:
                    prepared = await prepare_video_request(
                        shot.video_request,
                        store,
                        task_id=deps.task_id,
                    )
                except Exception as exc:
                    if strict and isinstance(exc, (S3DownloadError, StorageError)):
                        raise StorageError("s3", "prepare_video_references") from exc
                    record.status = "preparation_failed"
                    record.error = (
                        f"参考图 HTTPS 准备失败，尚未登记或提交视频，可修复后继续："
                        f"{type(exc).__name__}: {redact_url_queries(str(exc))[:400]}"
                    )
                    emit()
                    return
            candidate = local or record
            # Conditional put is the submission boundary, NOT best-effort telemetry.
            claimed = await store.claim_video_job(key, candidate.model_dump())
            if claimed and local:
                saved = local.model_dump()
            if not claimed:
                saved = await store.get_json(key)
                if not saved:
                    raise ValueError("视频任务已被占用但记录暂不可读，未提交新请求。")
        if saved:
            record = VideoResult.model_validate(saved)
            if record.request_digest != digest or record.segment_id != shot.segment_id:
                raise ValueError("已有视频任务与当前分镜请求不一致；禁止覆盖或重新收费提交。")
            # A known local ID can fill the narrow gap after POST succeeded but
            # the subsequent S3 write failed. Never trust browser-supplied IDs.
            if not record.task_id and previous:
                local = VideoResult.model_validate(previous)
                if local.request_digest == digest and local.task_id:
                    record = local
            if record.status in {"failed", "cancelled"}:
                emit()
                return
            if not record.task_id and record.callback_id and call.paths.uses_callback:
                call.callback_id = record.callback_id
                record.task_id = await worker.service.recover(call)
            if not record.task_id:
                record.status = "unknown"
                # 保留首次提交的 502 等真实原因，回执查询没有新结果时不覆盖它。
                if not record.error:
                    record.error = ("未取得视频任务 ID，可继续核对原回执，不会重复提交。" if record.callback_id
                                    else "未取得视频任务 ID，请人工核对受理结果，不会重复提交。")
                emit()
                return
        call.callback_id = record.callback_id
        # Existing jobs only need the task ID for GET; do not re-sign or change
        # canonical requests. Fresh HTTPS URLs never enter artifacts/digests.
        call.params = prepared if prepared is not None else shot.video_request
        if not saved:
            if call.paths.uses_callback:
                # Persist the non-secret receipt BEFORE the paid POST. A timeout
                # can later recover the bid from this callback, without reposting.
                await worker.service.prepare(call)
                record.callback_id = call.callback_id
                if strict:
                    await put_required_json(store, key, record.model_dump())
                elif not await store.put_json(key, record.model_dump()):
                    raise ValueError("回调登记未保存，未提交视频。")
            emit()
            # 付费边界再次核对，拒绝时不能误记为供应商拒单或受理结果不明。
            require_video_submission(job_key, digest, attempt)
            try:
                record.task_id = await worker.service.create(call)
            except Exception as exc:
                rejected = isinstance(exc, MediaBusinessError) or (
                    isinstance(exc, MediaHTTPError)
                    and 400 <= exc.status_code < 500
                    and exc.status_code != 408
                )
                record.status = "failed" if rejected else "unknown"
                detail = (
                    "网关明确拒绝提交，未自动重试。"
                    if rejected
                    else "提交未获有效任务 ID，不能确认远端是否已受理；禁止自动重投。"
                )
                record.error = f"{detail}{type(exc).__name__}: {redact_url_queries(str(exc))[:500]}"
                await save()
                return
            record.status = "submitted"
            await save()
        if record.status != "succeeded":
            deadline = time.monotonic() + worker.options.poll_timeout_seconds
            record.error = ""
            while time.monotonic() < deadline:
                try:
                    result = await asyncio.wait_for(
                        worker.service.get(call, record.task_id),
                        timeout=max(0.01, deadline - time.monotonic()),
                    )
                    if result.task_id and result.task_id != record.task_id:
                        raise ValueError("视频结果的 taskId 与当前任务不一致。")
                except Exception as exc:
                    record.status = "pending"
                    record.error = f"查询暂未完成（远端任务可能仍在运行）：{type(exc).__name__}: {redact_url_queries(str(exc))[:500]}"
                    await save()
                    return
                old_status = record.status
                result.message = redact_url_queries(result.message)
                record.provider_result = result
                status = result.task_status.strip().lower()
                # Failure takes precedence over a stale URL in an inconsistent response.
                if status in FAILED | CANCELLED:
                    record.status = "cancelled" if status in CANCELLED else "failed"
                    record.error = (
                        f"{provider} {result.task_status}: {result.code} {result.message}".strip()
                    )
                    await save()
                    return
                if result.video_url.strip():
                    record.status = "succeeded"
                    record.video_url = result.video_url.strip()
                    await save()
                    break
                # A success flag without a video URL is not yet a usable video.
                record.status = "running"
                if old_status != record.status:
                    await save()
                await asyncio.sleep(
                    min(worker.options.poll_interval_seconds, max(0, deadline - time.monotonic()))
                )
            else:
                record.status = "pending"
                record.error = "本轮等待已超时，未取消远端任务；点击继续查询即可使用同一任务 ID，不会重新生成。"
                await save()
                return
        if worker.options.archive_to_s3 and not record.s3_url:
            try:
                # 历史成功任务也可能缓存旧 CDN；只修正地址，保留原任务及请求摘要。
                if not record.video_url.startswith("s3://"):
                    resolved = video_url(record.video_url, worker.video_host)
                    if resolved != record.video_url:
                        record.video_url = resolved
                        if record.provider_result:
                            record.provider_result.video_url = resolved
                        record.warnings.append("归档前已按当前 VIDEO_HOST 修正旧 CDN 地址，复用原视频任务。")
                        await save()
                record.s3_url = await archive_video(
                    record.video_url, store, task_id=deps.task_id, segment_id=shot.segment_id
                )
                record.error = ""
            except (VideoDownloadError, InvalidVideoError, StorageError) as exc:
                record.error = str(exc)
                await save()
                if strict:
                    raise
                return
            await save()
        else:
            emit()

    async with worker.semaphore:
        async with deps.reporter.step(
            f"video_worker.{shot.segment_id}",
            stage="video_worker",
            model=shot.video_request.model if shot.video_request else "",
        ) as handle:
            handle.set_prompt(shot.prompt)
            try:
                await run()
            except VideoSubmissionBlocked:
                # 不生成虚假回执，保留上次真实结果供用户重新核对。
                raise
            except Exception as exc:
                if isinstance(exc, StorageError) or strict and isinstance(exc, (VideoDownloadError, InvalidVideoError)):
                    raise
                if strict and isinstance(exc, (S3UploadError, S3DownloadError)):
                    raise StorageError("s3", "video_journal") from exc
                # No claim/read success means no POST; preserve diagnostics without
                # overwriting an existing journal belonging to another request.
                record.status = "pending" if record.task_id else "unknown"
                record.error = (
                    f"视频任务未完成：{type(exc).__name__}: {redact_url_queries(str(exc))[:500]}"
                )
                emit()
            handle.set_output(json.dumps(record.model_dump(), ensure_ascii=False))
            if record.status != "succeeded" or record.error:
                handle.record.status = "partial"
    output = {"artifacts": {f"video_{shot.segment_id}": record.model_dump()}}
    if record.status != "succeeded" and record.status != "cancelled" or record.error and record.status != "cancelled":
        raise UnitFailed("视频段未完成：" + shot.segment_id + "：" + record.error, output)
    return output
