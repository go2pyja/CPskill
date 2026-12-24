"""Independently recorded paid image jobs with durable recovery."""

import asyncio
import hashlib
import time
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime
from langgraph.types import StreamWriter

from chain_parallelism.api_services.errors import MediaBusinessError, MediaHTTPError
from chain_parallelism.api_services.image_routes import ImageCatalog
from chain_parallelism.execution import UnitFailed
from chain_parallelism.infrastructure.s3 import S3UploadError
from chain_parallelism.infrastructure.storage import StorageError, put_required_json
from chain_parallelism.llm_gateway.structured import emit_event
from chain_parallelism.media_failure import explicit_rejection, image_failure
from chain_parallelism.media_worker.appearance import image_spec
from chain_parallelism.media_worker.external_images import accepted_external_image
from chain_parallelism.media_worker.identity import digest
from chain_parallelism.media_worker.image_retry import (
    POLICY,
    compatible_retry_policy,
    retry_delay,
    retryable_submission,
)
from chain_parallelism.media_worker.recovery import attempt_key, authorized_retry
from chain_parallelism.media_worker.schema import MediaPrompt, MediaResource
from chain_parallelism.media_worker.state import MediaState
from chain_parallelism.media_worker.uploads import uploaded_resource
from chain_parallelism.reference_cdn import read_reference_image


async def generate_image(
    state: MediaState, runtime: Runtime[Any], writer: StreamWriter, config: RunnableConfig
) -> dict:
    """读取 state 中的 image_job，使用上下文中的图片服务生成资产并返回产物增量。

    仅对账本已标记的可重试提交执行自动重试；成功记录直接复用，未知结果受恢复授权约束。
    调用期间会写入提交账本、归档结果并发送事件，不重新调用 Manager 编写提示词。
    """
    while True:
        try:
            return await _generate_image_attempt(state, runtime, writer, config)
        except UnitFailed as exc:
            failures = exc.output.get("artifacts", {}).values()
            if not any(row.get("automatic_retry_pending") for row in failures):
                raise


async def _generate_image_attempt(
    state: MediaState, runtime: Runtime[Any], writer: StreamWriter, config: RunnableConfig
) -> dict:
    """执行一次图片恢复判定或受账本保护的提交，保存成功产物或带恢复信息的失败增量。"""
    deps = runtime.context
    job = MediaPrompt.model_validate(state["image_job"])
    rid = job.resource_id
    image_id = job.asset_id or rid
    step = f"media_worker.{image_id}"
    store = deps.reporter.store

    def emit(kind: str, **data: Any) -> None:
        """附上资源及资产标识后发送图片执行事件，保持界面与具体任务对应。"""
        emit_event(writer, config, {
            "type": kind, "step": step, "resource_id": rid, "asset_id": image_id,
            "appearance": job.appearance.model_dump() if job.appearance else None, **data,
        })

    def failure_details(message, status, **extra):
        """汇总本次输入、尝试序号和失败原因，供持久化记录、界面及恢复检查使用。"""
        return {
            "resource_id": rid, "asset_id": image_id,
            "appearance_id": job.appearance.appearance_id if job.appearance else None,
            "error": message, "prompt": job.prompt, "aspect_ratio": job.aspect_ratio,
            "model": job.image_model,
            "submission_attempt": attempt, "submission_status": status, **extra,
        }

    if job.appearance and job.appearance.layout_lock:
        if job.appearance.representation == "top_down_layout":
            if job.reference_images or job.reference_image_hashes:
                raise ValueError("俯视布局图必须使用文生图")
        elif (len(job.reference_images) != 1
              or set(job.reference_image_hashes) != set(job.reference_images)):
            raise ValueError("场景 i2i 缺少实际来源图或内容哈希，不能退回文生图")

    async def use_original(reason):
        """采用可靠原图并保存结果；param reason 为不含签名地址的回退说明。"""
        ref = job.reference_source.model_dump()
        body, _ = await read_reference_image(store, ref["s3_uri"], task_id=deps.task_id)
        if hashlib.sha256(body).hexdigest() != ref["content_hash"]:
            raise ValueError("参考图内容已改变，不能回退原图")
        result = uploaded_resource(ref, rid, reason=reason)
        await deps.reporter.put_artifact(image_id, result, stage="media_worker")
        emit_event(writer, config, {"type": "image_complete", "step": step, "asset_id": result["asset_id"], "job_asset_id": image_id,
                                  "resource_id": rid, "image": result})
        return {"artifacts": {f"image_{image_id}": result}}

    payload = job.model_dump()
    if payload.get("appearance"):
        payload["appearance"] = image_spec(payload["appearance"])
    fingerprint = digest(payload)
    single_submission = (config.get("configurable") or {}).get("image_single_submission")
    key = (store.frame_redraw_job_key(deps.task_id, image_id) if single_submission
           else store.artifact_key("image_jobs_v2", deps.task_id, image_id))
    saved = await store.get_json(key)
    attempt = 1
    base_key = key
    manual_authorization = None
    policy = POLICY if (config.get("configurable") or {}).get("image_tool_retry") is True else None
    retry_from = None
    while saved:
        if saved.get("input_digest") != fingerprint:
            raise ValueError("图片任务输入发生变化，请新建任务")
        if saved.get("status") == "succeeded":
            artifact = MediaResource.model_validate(saved["result"]).model_dump()
            await deps.reporter.put_artifact(image_id, artifact, stage="media_worker")
            return {"artifacts": {f"image_{image_id}": artifact}}
        previous_failure = saved.get("failure") or {}
        if single_submission:
            message = "本版首帧的自动重画已提交，未取得成功回执。"
            failure = {**(previous_failure or failure_details(message, saved.get("status", "unknown"))),
                       "automatic_retry_pending": False}
            raise UnitFailed(message, {"artifacts": {f"failure_{image_id}": failure}})
        if job.reference_source:
            return await use_original("此前 i2i 失败或结果不明，未重复付费，已回退原图")
        manual_authorization = None
        # 旧版没有 retry_policy 的账本仍可恢复，但不能原样再投已明确拒绝的请求。
        rejected = explicit_rejection(image_failure(previous_failure))
        if rejected:
            following = await store.get_json(attempt_key(base_key, attempt + 1))
            if following:
                attempt += 1
                saved = following
                retry_from = None
                continue
        automatic = (policy and compatible_retry_policy(saved.get("retry_policy"))
                     and not saved.get("manual_authorization")
                     and saved.get("status") in {"failed", "unknown"}
                     and not rejected and previous_failure.get("retryable") is True)
        retry_from = saved if automatic and attempt <= policy["max_retries"] else None
        if (not retry_from and (saved.get("status") != "failed" or saved.get("manual_authorization")
                                or saved.get("retry_policy") or rejected)):
            manual_authorization = None if rejected else await authorized_retry(
                store, base_key=base_key, saved=saved, task_id=deps.task_id,
                asset_id=image_id, fingerprint=fingerprint, attempt=attempt,
                seal_digest=(config.get("configurable") or {}).get("ifc_image_recovery_seal", ""),
                session_id=(config.get("configurable") or {}).get("thread_id", ""),
            )
            if manual_authorization is None:
                external = await accepted_external_image(
                    store, base_key=base_key, saved=saved, task_id=deps.task_id,
                    asset_id=image_id, fingerprint=fingerprint, attempt=attempt,
                    seal_digest=(config.get("configurable") or {}).get("ifc_image_recovery_seal", ""),
                    session_id=(config.get("configurable") or {}).get("thread_id", ""),
                )
                if external is not None:
                    await deps.reporter.put_artifact(image_id, external, stage="media_worker")
                    emit_event(writer, config, {
                        "type": "image_complete", "step": step, "asset_id": image_id,
                        "job_asset_id": image_id, "resource_id": rid, "image": external,
                        "external_source": "OpenAI imagegen", "imported": True,
                    })
                    return {"artifacts": {f"image_{image_id}": external}}
                if automatic and attempt > policy["max_retries"]:
                    reason = "retry_exhausted"
                    message = "图片已完成三轮自动重试，仍未成功："
                elif saved.get("status") == "failed" and not saved.get("manual_authorization"):
                    reason = "not_retryable"
                    message = "图片请求被拒绝，请先修正参数或配置："
                elif saved.get("status") == "submitting":
                    reason = "submission_unresolved"
                    message = "此前图片提交尚未取得终态，请先核对提交结果；本次未重复提交："
                elif saved.get("manual_authorization"):
                    reason = "authorization_consumed"
                    message = "上次人工授权的一次重提已使用；再次重提需要新的确认："
                else:
                    reason = "confirmation_required"
                    message = "此前图片提交结果不明；尚未授权再次提交，请核对后确认重提："
                failure = failure_details(message + image_id, saved.get("status", "unknown"),
                    retry_block_reason=reason,
                    original_error=previous_failure.get("original_error") or previous_failure.get("error"),
                    model=previous_failure.get("model") or job.image_model, http_status=previous_failure.get("http_status"),
                    error_type=previous_failure.get("error_type"),
                    business_code=previous_failure.get("business_code"),
                    image_phase=previous_failure.get("image_phase"),
                    retry_round=previous_failure.get("retry_round"), max_retries=previous_failure.get("max_retries"))
                emit("image_error", message=failure["error"], **failure)
                raise UnitFailed(failure["error"], {"artifacts": {f"failure_{image_id}": failure}})
        attempt += 1
        key = attempt_key(base_key, attempt)
        saved = await store.get_json(key)
    if retry_from:
        previous = retry_from["failure"]
        delay = max(0, retry_from["retry_not_before"] - time.time())
        emit("image_retry", **{**previous, "automatic_retry_pending": True,
             "retry_round": attempt - 1, "next_submission_attempt": attempt,
             "retry_delay_seconds": delay, "message": f"图片将在退避等待后进行第 {attempt - 1}/3 轮重试"})
        await asyncio.sleep(delay)
    reservation = {
        "input_digest": fingerprint,
        "submission_attempt": attempt,
        "status": "submitting",
    }
    if manual_authorization:
        reservation["manual_authorization"] = manual_authorization
    elif policy:
        reservation["retry_policy"] = policy
    submitted = False

    # Every POST has a separate claimed journal. HTTP/graph layers do not retry it.
    try:
        async with deps.media_worker.semaphore:
            call = ImageCatalog.get("byteplus")
            call.params.model = job.image_model
            call.params.prompt = job.prompt
            call.params.ratio = job.aspect_ratio
            if job.reference_images:
                for uri, expected_hash in job.reference_image_hashes.items():
                    body, _ = await read_reference_image(store, uri, task_id=deps.task_id)
                    if hashlib.sha256(body).hexdigest() != expected_hash:
                        raise ValueError("来源图片内容已改变，拒绝提交旧绑定")
                call.params.image = [
                    await deps.reporter.store.reference_image_url(
                        uri, task_id=deps.task_id, expires_in=7200
                    )
                    for uri in job.reference_images
                ]
            if not await store.claim_json(key, reservation):
                raise UnitFailed("图片提交已登记，请核对原任务，未重复提交：" + image_id)
            async with deps.reporter.step(
                step, stage="media_worker", model=call.params.model
            ) as handle:
                handle.set_prompt(job.prompt)
                emit("image_start", model=call.params.model, submission_attempt=attempt,
                     retry_round=attempt - 1, max_retries=policy["max_retries"] if policy else None)
                submitted = True
                images = await deps.media_worker.image_service.generate_assets(
                    call,
                    task_id=deps.task_id,
                    name=image_id,
                )
                if len(images) != 1:
                    raise ValueError("one reference image is required per resource")
                if job.appearance and job.appearance.layout_lock and not images[0].content_sha256:
                    raise ValueError("场景图片缺少内容哈希，不能建立下游绑定")
                result = MediaResource(
                    **job.model_dump(), s3_url=images[0].s3_url, https_url=images[0].https_url,
                    content_sha256=images[0].content_sha256,
                )
                artifact = result.model_dump()
                await put_required_json(
                    store, key, {**reservation, "status": "succeeded", "result": artifact}
                )
                handle.set_artifact(
                    await deps.reporter.put_artifact(image_id, artifact, stage="media_worker")
                )
                emit("image_complete", image=artifact, submission_attempt=attempt,
                     retry_round=attempt - 1, max_retries=policy["max_retries"] if policy else None)
                return {"artifacts": {f"image_{image_id}": artifact}}
    except Exception as exc:
        rejected = getattr(exc, "image_phase", None) != "download" and (isinstance(exc, MediaBusinessError) or (
            isinstance(exc, MediaHTTPError)
            and 400 <= exc.status_code < 500
            and exc.status_code != 408
        ))
        failure = failure_details(str(exc)[:600] or type(exc).__name__,
            ("failed" if rejected else "unknown") if submitted else "not_submitted",
            error_type=type(exc).__name__,
            http_status=exc.status_code if isinstance(exc, MediaHTTPError) else None,
            business_code=exc.code if isinstance(exc, MediaBusinessError) else None,
            image_phase=getattr(exc, "image_phase", None),
            retry_round=attempt - 1, max_retries=policy["max_retries"] if policy else None)
        retryable = bool(policy and not manual_authorization and submitted and retryable_submission(exc)
                         and not explicit_rejection(image_failure(failure)))
        pending = retryable and attempt <= policy["max_retries"]
        failure.update(retryable=retryable, automatic_retry_pending=pending,
            retry_block_reason="retry_exhausted" if retryable and not pending else None)
        if submitted:
            # 已确认成功的日志不可被后续产物保存失败覆盖。
            if "artifact" not in locals():
                await put_required_json(
                    store, key, {**reservation, "status": failure["submission_status"], "failure": failure,
                                 **({"retry_not_before": time.time() + retry_delay(attempt)} if pending else {})}
                )
        if isinstance(exc, StorageError):
            raise
        if job.reference_source:
            return await use_original(f"i2i 不可用（{type(exc).__name__}），已回退原图")
        if isinstance(exc, S3UploadError) and getattr(deps.reporter, "strict_artifacts", False):
            raise StorageError("s3", "upload_image") from exc
        if not pending:
            emit("image_error", message=failure["error"], **failure)
        raise UnitFailed(
            "图片生成失败：" + image_id, {"artifacts": {f"failure_{image_id}": failure}}
        ) from exc
