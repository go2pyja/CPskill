"""主 Runtime 内的字幕交付：识别调用可审计，媒体处理可独立恢复。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from copy import deepcopy
from datetime import UTC, datetime
from time import perf_counter
from urllib.parse import urlsplit

from langchain_core.runnables import RunnableLambda

from chain_parallelism.api_services.asr import recover_cached_transcript
from chain_parallelism.execution import UnitFailed
from chain_parallelism.infrastructure.storage import put_required_json
from chain_parallelism.llm_gateway.structured import emit_event
from chain_parallelism.subtitles.formatting import render_ass, render_srt, validate_utterances
from chain_parallelism.tasks.recording import recorded_node
from chain_parallelism.video_concat.client import EPISODE_MAX_DURATION_MS, legacy_delivery_limit_ms

# 音轨与识别台账保留旧身份；校对协议和字幕文件各自版本化，避免旧预约输入冲突。
FORMAT_VERSION = 1
PROVIDER = "byteplus-seed-asr-2.0"


def _digest(value):
    """只摘要稳定参数，临时签名地址不参与付费请求身份。"""
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()


def _now():
    """所有审计时间统一使用带时区的 UTC。"""
    return datetime.now(UTC).isoformat()


def _safe_error(exc):
    """服务商可能回显音轨链接；错误可查看，但不暴露签名与认证信息。"""
    text = re.sub(r"https?://[^\s\"'<>]+", "[已隐藏链接]", str(exc))
    return re.sub(r"(?i)(?:Basic|Bearer)\s+\S+", "[已隐藏凭据]", text)[:1200]


class AsrCallFailed(RuntimeError):
    """携带已持久化的调用记录，交付失败时仍可展示受理状态。"""

    def __init__(self, record):
        self.record = record
        super().__init__(record.get("error") or "语音识别未完成。")


def _asr_identity(task_id, source):
    """音轨内容相同且识别协议相同才复用；服务商未暴露可选模型参数。"""
    checksum = source.get("audio_sha256", "")
    duration = source.get("duration_ms")
    if not re.fullmatch(r"[a-f0-9]{64}", checksum):
        raise ValueError("音轨缺少有效的内容摘要，未调用语音识别。")
    if isinstance(duration, bool) or not isinstance(duration, int) or duration <= 0:
        raise ValueError("音轨缺少实际时长，未调用语音识别。")
    return _digest({"task_id": task_id, "audio_sha256": checksum, "provider": PROVIDER, "format": "wav"})


async def transcribe_once(*, task_id, source, store, service):
    """先原子登记，再发送一次；超时及崩溃后的恢复不自动重复付费。"""
    identity = _asr_identity(task_id, source)
    key = store.asr_job_key(task_id, identity)
    saved = await store.get_json(key)
    if saved is not None:
        return _reuse_asr(saved, identity)

    # 签名失败还没有调用服务商，无需占用一次付费提交许可。
    audio_url = await store.audio_download_url(source["audio_uri"], task_id=task_id)
    record = {
        "version": 1, "input_digest": identity, "task_id": task_id,
        "call_id": uuid.uuid4().hex, "provider": PROVIDER,
        "audio_uri": source["audio_uri"], "audio_sha256": source["audio_sha256"],
        "audio_duration_ms": source["duration_ms"], "format": "wav",
        "status": "running", "submission_status": "unknown", "request_id": None,
        "started_at": _now(), "finished_at": None, "elapsed_ms": None,
        "usage_unit": "audio_seconds", "usage_quantity": source["duration_ms"] / 1000,
        "usage_status": "measured_input", "cost": None, "currency": None,
        "billing_status": "unknown", "attempt": 1,
        "record_uri": store.object_url(key),
    }
    if not await store.claim_json(key, record):
        saved = await store.get_json(key)
        if saved is None:
            raise ValueError("识别预约已存在但无法读取，未重复提交。")
        return _reuse_asr(saved, identity)

    started = perf_counter()
    try:
        # 实际调用音频识别接口
        transcript = await service.transcribe_url(audio_url=audio_url, audio_format="wav")
    except (Exception, asyncio.CancelledError) as exc:
        # 只有明确的输入/认证拒绝可视为确定失败；网关 5xx、断连或取消均不能证明未受理。
        status_code = getattr(exc, "status_code", None)
        definite = status_code in {400, 401, 403}
        record.update(status="failed" if definite else "unknown", error=_safe_error(exc),
                      error_type=type(exc).__name__, http_status=status_code,
                      elapsed_ms=round((perf_counter() - started) * 1000), finished_at=_now())
        if definite:
            record["submission_status"] = "rejected"
        if not definite:
            record["error"] = ("识别受理结果未知；接口没有查询入口，恢复不会重新付费提交。 "
                               + record["error"])
        # 即使取消时最终写入失败，最初的原子预约仍会阻止下次重复付费。
        if isinstance(exc, asyncio.CancelledError):
            try:
                await asyncio.wait_for(put_required_json(store, key, record), 5)
            except (Exception, asyncio.CancelledError):
                pass
            raise
        await put_required_json(store, key, record)
        raise AsrCallFailed(record) from exc

    record.update(status="succeeded", submission_status="completed", request_id=transcript["request_id"],
                  finished_at=_now(), elapsed_ms=round((perf_counter() - started) * 1000),
                  transcript=transcript)
    # 完整网关回执只归档到调用台账，控制台和普通阶段输出使用规范化文本。
    raw_response = transcript.pop("raw_response", None)
    if raw_response is not None:
        record["raw_response"] = raw_response
    # 成功回执先落库，后续排版/烧录或状态上报失败不再触发识别。
    await put_required_json(store, key, record)
    return {k: v for k, v in record.items() if k != "raw_response"}


def _reuse_asr(saved, identity):
    """预约不是任务查询凭证；没有成功回执就不能自动发送第二次 POST。"""
    if saved.get("version") != 1 or saved.get("input_digest") != identity:
        raise ValueError("语音识别记录与当前音轨不匹配，未提交。")
    if saved.get("status") == "succeeded" and isinstance(saved.get("transcript"), dict):
        return {**{k: v for k, v in saved.items() if k != "raw_response"},
                "transcript": recover_cached_transcript(saved["transcript"], saved.get("raw_response")),
                "reused": True}
    record = deepcopy(saved)
    if record.get("status") != "failed":
        record["status"] = "unknown"
        record["error"] = "已有语音识别提交的结果未知；此接口不支持重新查询，未重复付费提交。"
    raise AsrCallFailed(record)


async def _phase(name, unit, inputs, operation, *, runtime, writer, config):
    """使用已有阶段记录器和 LangSmith 链路，不增加 Manager 工具或图节点。"""
    async def execute(state, config):
        async def invoke(_inputs):
            async with runtime.context.reporter.step(name, stage="subtitles", params={"unit": unit}):
                try:
                    value = await operation()
                except AsrCallFailed as exc:
                    raise UnitFailed(str(exc), {"artifacts": {name: exc.record}}) from exc
                return {"artifacts": {name: value}}

        return await RunnableLambda(invoke, name=name).ainvoke(state, config=config)

    action = recorded_node(name, execute, record_stage=name, record_unit=unit)
    return await action(inputs, runtime, writer, config)


async def deliver_subtitled_video(*, task_id, urls, revision, segment_ids,
                                 runtime, writer, config, clean_video=None,
                                 phase="prepare", review_mode="verbatim", instructions="", edits=None, cuts=None,
                                 episode_limit=False, max_duration_ms=None):
    """按图节点执行准备或交付阶段；准备结果落盘后才允许独立校对和烧录。"""
    if phase not in {"prepare", "finish"}:
        raise ValueError("未知字幕交付阶段")
    deps = runtime.context
    reporter, client = deps.reporter, deps.video_concat.client
    store = reporter.store
    delivery_id = _digest({"source": revision, "format_version": FORMAT_VERSION})
    key = store.video_job_key(task_id, "ifc_subtitles_" + delivery_id)
    saved = await store.get_json(key) or {}
    if saved and saved.get("input_digest") != delivery_id:
        raise ValueError("字幕交付记录与当前成片不匹配。")
    delivery = {**deepcopy(saved), "input_digest": delivery_id, "source_revision": revision,
                "format_version": FORMAT_VERSION, "status": "pending"}
    if episode_limit:
        delivery["episode_limit"] = True
    limit_args = {}
    if delivery.get("episode_limit"):
        limit = saved.get("max_duration_ms") or max_duration_ms
        if limit is None:
            limit = legacy_delivery_limit_ms(task_id) if saved.get("episode_limit") else EPISODE_MAX_DURATION_MS
        delivery["max_duration_ms"] = limit
        limit_args = {"episode_limit": True, "max_duration_ms": limit}
    delivery.pop("error", None)
    delivery.pop("error_type", None)
    refs = dict(saved.get("stage_record_refs") or {})
    delivery["stage_record_refs"] = refs

    async def publish(status):
        """先保存恢复记录，再发送界面事件；上报失败不会使已付费结果丢失。"""
        delivery["status"] = status
        await put_required_json(store, key, deepcopy(delivery))
        await reporter.put_artifact("subtitles", deepcopy(delivery), stage="subtitles", required=True)
        emit_event(writer, config, {"type": "artifact", "step": "subtitles", "artifact": deepcopy(delivery)})

    async def run_phase(name, inputs, operation):
        """让阶段回放引用也汇入父节点，避免审计产物被重复登记。"""
        result = await _phase(name, delivery_id, inputs, operation, runtime=runtime, writer=writer, config=config)
        refs.update(result.get("stage_record_refs") or {})
        return result["artifacts"][name]

    try:
        source = delivery.get("clean_video")
        if phase == "finish" and (not source or not isinstance(delivery.get("transcript"), dict)):
            raise ValueError("字幕音轨和识别结果尚未准备完成，未调用校对或烧录。")
        if not source or not source.get("audio_uri"):
            # 已有无字幕成片时只抽音轨；首次执行则把拼接和抽音轨合并为一次 Lambda。
            # 调用前冻结输入；若 Lambda 成功但交付清单写入失败，恢复不能改变已预约的 urls。
            # 该if支 完成音轨wav的抽取
            inputs = delivery.get("prepare_urls")
            if inputs is None:
                inputs = [clean_video["output_uri"]] if clean_video else urls
                delivery["prepare_urls"] = list(inputs)
                if cuts and not clean_video:
                    delivery["prepare_cuts"] = cuts
            await publish("preparing")
            cut_args = {"edits": delivery["prepare_cuts"]} if delivery.get("prepare_cuts") else {}
            source = await run_phase("subtitles.prepare", {"task_id": task_id, "urls": inputs, "revision": revision, **cut_args},
                lambda: client.prepare_subtitles(task_id=task_id, urls=inputs, revision=revision,
                    **cut_args, **limit_args,
                    retry_failed=saved.get("status") == "failed"))
            source = {**source, "status": "succeeded", "revision": revision, "input_digest": revision,
                      "clip_count": len(urls), "segment_ids": segment_ids}
            delivery["clean_video"] = source
            if edits:
                source["edits"] = deepcopy(edits)
            await publish("transcribing")
        elif phase == "prepare":
            await publish("transcribing")

        async def recognize():
            return await transcribe_once(task_id=task_id, source=source, store=store, service=deps.asr_service)

        if phase == "prepare":
            record = await run_phase("subtitles.asr", {"task_id": task_id, "audio_sha256": source["audio_sha256"],
                "audio_uri": source["audio_uri"], "audio_duration_ms": source["duration_ms"], "provider": PROVIDER}, recognize)
            delivery["asr"] = {k: v for k, v in record.items() if k not in {"transcript", "raw_response"}}
            delivery["transcript"] = record["transcript"]
            await publish("ready_for_review")
            return delivery
        await publish("formatting")
        if review_mode == "llm":
            from chain_parallelism.subtitles.validation import build_evidence
            from chain_parallelism.subtitles.formatting import render_document_ass, render_document_srt
            from chain_parallelism.subtitles.review import review_once

            evidence = build_evidence(delivery["transcript"], duration_ms=source["duration_ms"],
                                      width=source["width"], height=source["height"])
            if evidence.units:
                await publish("reviewing")
                document, review_record = await review_once(task_id=task_id, evidence=evidence,
                    deps=getattr(deps, "srt_worker", None), instructions=instructions,
                    store=store, writer=writer, config=config,
                    source_identity={"audio_sha256": source["audio_sha256"], "source_revision": revision})
                delivery["document"] = document.model_dump(mode="json")
                delivery["review"] = review_record
                # 校对工程先落盘，烧录失败只复用此版本，不再请求 LLM。
                await publish("reviewed")
                cues = document.cues
                srt, ass = render_document_srt(document), render_document_ass(document)
            else:
                cues, srt = [], ""
                ass = render_ass([], width=source["width"], height=source["height"])
        elif review_mode == "verbatim":
            cues = validate_utterances(delivery["transcript"], source["duration_ms"])
            srt = render_srt(cues)
            ass = render_ass(cues, width=source["width"], height=source["height"])
        else:
            raise ValueError("未知字幕校对模式")
        caption_revision = _digest({"source": revision, "srt": srt, "ass": ass, "version": FORMAT_VERSION})
        delivery["revision"] = caption_revision
        for extension, body, mime in (("srt", srt, "application/x-subrip; charset=utf-8"),
                                      ("ass", ass, "text/x-ssa; charset=utf-8")):
            # 已保存 URI 保持跨日期稳定；格式改变会生成新的字幕版本。
            uri = delivery.get(extension + "_uri") if saved.get("revision") == caption_revision else None
            filename = f"subtitles_{task_id}_ifc_{caption_revision}.{extension}"
            path = store.media_key(task_id, filename)
            if uri:
                parsed = urlsplit(uri)
                # 允许旧日期下的同一版本产物；拒绝从损坏清单覆盖其他任务或对象。
                root = path.rsplit("/", 3)[0]
                expected = re.escape(root) + r"/\d{4}-\d{2}-\d{2}/" + re.escape(task_id + "/" + filename)
                if (parsed.scheme != "s3" or parsed.netloc != urlsplit(store.object_url(path)).netloc
                        or parsed.query or parsed.fragment or not re.fullmatch(expected, parsed.path.lstrip("/"))):
                    raise ValueError("已保存字幕文件不属于当前任务或版本。")
                path = parsed.path.lstrip("/")
            await store.put_bytes(path, body.encode("utf-8"), mime)
            delivery[extension + "_uri"] = store.object_url(path)

        if not cues:
            delivery["final_video"] = source
            delivery.pop("error", None)
            delivery.pop("error_type", None)
            await publish("no_speech")
            return delivery

        if (saved.get("revision") == caption_revision
                and saved.get("final_video", {}).get("status") == "succeeded"
                and saved.get("final_video", {}).get("revision") == caption_revision
                and saved.get("final_video", {}).get("output_uri")):
            delivery["final_video"] = saved["final_video"]
            await publish("succeeded")
            return delivery

        await publish("rendering")
        final = await run_phase("subtitles.burn", {"task_id": task_id, "video_uri": source["output_uri"],
            "ass_uri": delivery["ass_uri"], "revision": caption_revision},
            lambda: client.burn_subtitles(task_id=task_id, video_uri=source["output_uri"],
                ass_uri=delivery["ass_uri"], revision=caption_revision, clip_count=source["clip_count"],
                # Re-entering prepare after a failed burn resets its display status.
                # The Lambda journal verifies the prior failure and the exact caption revision.
                retry_failed=saved.get("revision") == caption_revision, **limit_args))
        duration_ms = final["duration_ms"] if delivery.get("episode_limit") else source["duration_ms"]
        delivery["final_video"] = {**final, "status": "succeeded", "revision": caption_revision,
            "input_digest": caption_revision, "segment_ids": segment_ids, "duration_ms": duration_ms,
            "duration_seconds": duration_ms / 1000}
        if source.get("edits"):
            delivery["final_video"]["edits"] = deepcopy(source["edits"])
        delivery.pop("error", None)
        delivery.pop("error_type", None)
        await publish("succeeded")
        return delivery
    except Exception as exc:
        cause = exc.__cause__ if isinstance(exc, UnitFailed) else exc
        if isinstance(cause, AsrCallFailed):
            delivery["asr"] = deepcopy(cause.record)
        delivery.update(error=_safe_error(exc), error_type=type(cause).__name__)
        status = "unknown" if delivery.get("asr", {}).get("status") == "unknown" else "failed"
        try:
            await publish(status)
        except Exception:
            # 仍将内存中的产物交给父阶段记录器；不把上报失败转成第二次媒体请求。
            delivery["status"] = status
        raise UnitFailed("字幕交付未完成：" + delivery["error"],
                         {"artifacts": {"subtitles": delivery}, "stage_record_refs": refs,
                          "last_status": "partial"}) from exc
