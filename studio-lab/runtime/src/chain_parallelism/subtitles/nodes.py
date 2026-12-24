"""主图的字幕交付适配器；完整任务状态止于此处，不进入字幕 Agent 上下文。"""

from copy import deepcopy

from chain_parallelism.creative.dialog_media import (
    effective_stop,
    media_failure_update,
    require_production_approval,
)
from chain_parallelism.execution import UnitFailed
from chain_parallelism.infrastructure.storage import put_required_json
from chain_parallelism.llm_gateway.structured import emit_event
from chain_parallelism.subtitles.policy import asr_subtitles_enabled
from chain_parallelism.subtitles.service import deliver_subtitled_video
from chain_parallelism.tasks.recording import recorded_node


async def review_and_render(state, runtime, writer, config):
    """一个串行节点完成校对与交付；关闭字幕或提前停止时不产生任何调用。"""
    production = state.get("request", {}).get("production") or {}
    if production.get("interaction_mode", "auto") == "review" and (state.get("dialog") or {}).get("media_failure"):
        # 前面的图片、视频或抽轨尚未完成，不再用残留底片进入后期字幕。
        return {}
    if effective_stop(state) != "video_concat" or not asr_subtitles_enabled(production):
        return {}
    require_production_approval(state)
    # 无字幕任务连数据库阶段记录也跳过，启用时才记录字幕的交付节点。
    action = recorded_node("srt_worker", _review_and_render, record_stage="subtitles.delivery")
    try:
        return await action(state, runtime, writer, config)
    except UnitFailed as exc:
        if production.get("interaction_mode", "auto") != "review":
            raise
        return media_failure_update(state, exc.output)


async def _review_and_render(state, runtime, writer, config):
    """宿主只提取字幕请求；完整图状态不会传给 review_subtitles。"""
    production = state["request"]["production"]
    prepared = (state.get("artifacts") or {}).get("subtitles") or {}
    source = prepared.get("clean_video") or {}
    if not source.get("output_uri") or not prepared.get("source_revision"):
        raise ValueError("缺少已准备的无字幕成片，不能开始字幕校对。")
    deps = runtime.context
    try:
        delivery = await deliver_subtitled_video(task_id=deps.task_id,
            urls=prepared.get("prepare_urls") or [source["output_uri"]],
            revision=prepared["source_revision"], segment_ids=source.get("segment_ids", []),
            runtime=runtime, writer=writer, config=config, phase="finish",
            review_mode=production.get("subtitle_review", "verbatim"),
            instructions=production.get("subtitle_instructions", ""))
        final = delivery["final_video"]
        omitted = source.get("omitted_segment_ids")
        if omitted:
            final["omitted_segment_ids"] = list(omitted)
            delivery["clean_video"]["omitted_segment_ids"] = list(omitted)
        manifest = deepcopy((state.get("artifacts") or {}).get("render_manifest") or {})
        artifacts = {"subtitles": delivery, "video_concat": final}
        if manifest:
            # 只更新交付状态，媒体缓存始终指向无字幕成片。
            manifest.update(status="completed", concat=delivery["clean_video"])
            key = deps.reporter.store.video_job_key(deps.task_id, "ifc_render_" + manifest["input_digest"])
            await put_required_json(deps.reporter.store, key, manifest)
            await deps.reporter.put_artifact("render_manifest", manifest, stage="render")
            artifacts["render_manifest"] = manifest
        await deps.reporter.put_artifact("concat_result", final, stage="video_concat")
        emit_event(writer, config, {"type": "artifact", "step": "video_concat", "artifact": final})
        return {"artifacts": artifacts, "stage_record_refs": delivery.get("stage_record_refs", {}),
                "last_task": "video_concat", "last_status": "completed"}
    except UnitFailed as exc:
        exc.output.setdefault("artifacts", {}).setdefault("video_concat", source)
        raise
    except Exception as exc:
        # 即使最终投影写入失败，已保存的字幕和烧录记录也能在下一次恢复中复用。
        raise UnitFailed("字幕交付结果保存失败：" + str(exc),
                         {"last_status": "partial", "artifacts": {"subtitles": prepared}}) from exc
