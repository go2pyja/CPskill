"""Review newly generated openings before handing them to the existing human review."""

import asyncio
import logging
from copy import deepcopy

from langchain_core.runnables import RunnableConfig
from langgraph.runtime import Runtime
from langgraph.types import StreamWriter

from chain_parallelism.execution import UnitFailed
from chain_parallelism.infrastructure.storage import StorageError
from chain_parallelism.media_worker.identity import digest

from . import episode_v2_media as media
from .frame_assessment import assess_frame
from .frame_review_archive import review_archive_key
from .image_prompt import validate_image_prompt

logger = logging.getLogger(__name__)


def review_basis(pair):
    return digest(["opening-review-v1", pair["image_prompt"], pair["video_prompt"]])


def _with_segment(state, sid, pair, frame):
    art = state["artifacts"]
    return {**state, "artifacts": {**art, "prompt_pairs": {**art["prompt_pairs"], sid: pair},
                                   "first_frames": {**art["first_frames"], sid: frame}}}


async def _save_once(store, key, report):
    # Concurrent recovery can reach the same assessment. Only the winning prompt may trigger a redraw.
    if await store.claim_json(key, report):
        return report
    saved = await store.get_json(key)
    if not saved or any(saved.get(k) != report[k] for k in ("task_id", "segment_id", "frame_revision", "basis")):
        raise ValueError("无法核实本版首帧的归档审查记录。")
    return saved


async def _assess(state, runtime, writer, config, sid, pair, frame, *, original_prompt, parent=None, allow_rewrite=True):
    ctx = runtime.context
    store = ctx.reporter.store
    revision, basis = frame["revision"], review_basis(pair)
    key = review_archive_key(store, ctx.task_id, sid, revision, basis)
    identity = dict(task_id=ctx.task_id, segment_id=sid, frame_revision=revision, basis=basis)
    saved = await store.get_json(key)
    if saved is not None:
        if any(saved.get(k) != v for k, v in identity.items()):
            raise ValueError("首帧审查记录与当前任务或版本不匹配。")
        return saved
    evidence = _with_segment(state, sid, {**pair, "image_prompt": original_prompt}, frame)
    try:
        finding = await assess_frame(evidence, runtime, writer, config, segment_id=sid, allow_rewrite=allow_rewrite)
    except StorageError:
        raise
    except Exception:
        logger.exception("Opening frame assessment unavailable for %s", sid)
        finding = {"status": "unavailable", "observation": "", "suggestion": "本次未能完成看图，请人工核对首帧和起始动作。",
                   "revised_image_prompt": ""}
    report = {**finding, **identity, "stage": "initial" if allow_rewrite else "recheck",
              "image_prompt": pair["image_prompt"], "video_prompt": pair["video_prompt"],
              "review_image_prompt": original_prompt, "prompt_version": pair.get("version", 1)}
    if parent:
        report["original_frame_revision"] = parent
    if allow_rewrite and report["status"] == "mismatch":
        new_pair = _repair_pair(pair, report)
        corrected = _with_segment(state, sid, new_pair, frame)
        report["replacement_frame_revision"] = media._image_job(corrected, "first_frames", sid)[1]
    return await _save_once(store, key, report)


def _repair_pair(pair, initial):
    prompt = validate_image_prompt({"image_prompt": initial["revised_image_prompt"]})
    if prompt == pair["image_prompt"]:
        raise ValueError("首帧修正词必须落实观察到的偏差。")
    return {**pair, "image_prompt": prompt, "version": pair.get("version", 1) + 1,
            "review_parent_revision": initial["frame_revision"]}


async def _segment(state, runtime, writer, config, sid):
    art, ctx = state["artifacts"], runtime.context
    pair, frame = art["prompt_pairs"][sid], art["first_frames"][sid]
    previous_review = (art.get("frame_review_index") or {}).get(sid, {}).get(frame["revision"], {})
    allow_rewrite = not previous_review.get("redraw_used", False)
    initial = await _assess(state, runtime, writer, config, sid, pair, frame, original_prompt=pair["image_prompt"],
                            parent=frame.get("review_parent_revision") if not allow_rewrite else None,
                            allow_rewrite=allow_rewrite)
    if initial["status"] != "mismatch" or initial["stage"] == "recheck":
        return [initial], None
    revised = _repair_pair(pair, initial)
    corrected = _with_segment(state, sid, revised, frame)
    job, revision, details = media._image_job(corrected, "first_frames", sid)
    if revision != initial["replacement_frame_revision"]:
        raise ValueError("首帧重画的输入与已登记的修正不一致。")
    store = ctx.reporter.store
    failure_basis = digest(["redraw_failed", initial["basis"], revision])
    failure_key = review_archive_key(store, ctx.task_id, sid, frame["revision"], failure_basis)
    failed = await store.get_json(failure_key)
    if failed:
        return [failed], None
    try:
        generated = await media._generate_version(runtime, writer, config, job, revision, single_submission=True)
        image = generated["artifacts"]["image_" + job.asset_id]
        await media._verify_image(store, ctx.task_id, job.resource_id, image)
    except UnitFailed:
        failed = {**initial, "basis": failure_basis, "status": "redraw_failed",
                  "suggestion": "自动重画未取得成功回执，已保留原首帧。" + initial["suggestion"]}
        return [await _save_once(store, failure_key, failed)], None
    replacement = {"revision": revision, "image": image, **details}
    final = await _assess(corrected, runtime, writer, config, sid, revised, replacement,
                          original_prompt=pair["image_prompt"], parent=frame["revision"], allow_rewrite=False)
    return [initial, final], (revised, replacement, generated)


async def audit_node(state, runtime: Runtime, writer: StreamWriter, config: RunnableConfig):
    art = state["artifacts"]
    frames, pairs = dict(art["first_frames"]), dict(art["prompt_pairs"])
    index = deepcopy(art.get("frame_review_index") or {})
    issues = dict(art.get("frame_review_issues") or {})
    targets = []
    for sid in state["dialog"].get("targets") or frames:
        frame = frames[sid]
        indexed = index.get(sid, {}).get(frame["revision"], {})
        if indexed.get("prompt_basis") != review_basis(pairs[sid]):
            targets.append(sid)
    limit = asyncio.Semaphore(4)

    async def run(sid):
        async with limit:
            return await _segment(state, runtime, writer, config, sid)

    # Wait for siblings to finish archiving their receipts even when one storage operation fails.
    outcomes = await asyncio.gather(*(run(sid) for sid in targets), return_exceptions=True)
    for item in outcomes:
        if isinstance(item, BaseException):
            raise item
    update = {"artifacts": {}, "dialog": {**state["dialog"], "next_node": "creative_review"}}
    delta = update["artifacts"]
    versions = dict(art.get("image_versions") or {})
    changed = False
    for sid, (reports, correction) in zip(targets, outcomes, strict=True):
        if correction:
            changed = True
            previous = frames[sid]
            pairs[sid], frames[sid], generated = correction
            rid = frames[sid]["image"]["resource_id"]
            versions[rid] = {**versions.get(rid, {}), previous["revision"]: previous, frames[sid]["revision"]: frames[sid]}
            media._worker_update(update, generated)
        for report in reports:
            index.setdefault(sid, {})[report["frame_revision"]] = {
                "basis": report["basis"], "status": report["status"],
                "prompt_basis": review_basis(report),
                "redraw_used": bool(report.get("replacement_frame_revision") or report["stage"] == "recheck")}
        final = reports[-1]
        issues.pop(sid, None)
        if final["status"] != "pass":
            issues[sid] = {"frame_revision": final["frame_revision"], "basis": review_basis(pairs[sid]),
                           "suggestion": final["suggestion"] or final["observation"]}
    delta.update(frame_review_index=index, frame_review_issues=issues)
    if changed:
        delta.update(prompt_pairs=pairs, first_frames=frames, image_versions=versions,
                     render_manifest=deepcopy(art["render_manifest"]))
        media._prune(state, update)
        for name, stage in (("prompt_pairs", "creative"), ("first_frames", "media_worker"), ("render_manifest", "render")):
            await media._publish(runtime, writer, config, name, delta[name], stage)
    return update
