"""Studio Lab media adapter. Production compiles and renders. No network on import or plan."""

from __future__ import annotations

import asyncio
import hashlib
import re
import sqlite3
from contextlib import AsyncExitStack, asynccontextmanager, closing
from copy import copy
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit


def _delivery(state, m):
    # Validate the same ordered, archived clips and edit contract as _deliver.
    a, d = state["artifacts"], state.get("dialog") or {}
    expected = m._ids(state, "videos")
    selected = d.get("delivery_segments")
    if selected is None:
        selected = expected
    sources = [s for s in m.editable_segments(a) if s["segment_id"] in selected]
    if (
        not selected
        or selected != [k for k in expected if k in selected]
        or ([s["segment_id"] for s in sources] != selected)
    ):
        raise ValueError("交付清单须按审定顺序选择已成功归档的片段。")
    groups = {g["segment_id"]: g for g in a["video_groups"]["groups"]}
    for src in sources:
        if m._video_job(state, groups[src["segment_id"]])[1] != src["archive_revision"]:
            raise ValueError(f"{src['segment_id']} 分段视频已过期。")
    edits = d.get("delivery_edits")
    if edits:
        edits = m.approved_edits(sources, [m.SegmentEdit.model_validate(e) for e in edits])
    limit = d.get("delivery_max_duration_ms") or m.legacy_delivery_limit_ms(state["request"].get("task_id"))
    revision = m.digest(dict(episode_sources=sources, edits=edits, max_duration_ms=limit))
    return [
        dict(
            phase="delivery",
            key="video_concat",
            refs=selected,
            edits=edits,
            revision=revision,
            max_duration_ms=limit,
            asr=m.asr_subtitles_enabled(state["request"]["production"]),
            model="video_concat",
            prompt="",
        )
    ]


def plan(state, phase, targets=None, *, _store=None):
    """Compile ordered inputs without submitting jobs, building clients or signing URLs."""
    from chain_parallelism.creative import episode_v2_media as m
    from chain_parallelism.creative import episode_v2_workflow as workflow

    internal = workflow.MEDIA_PHASES[phase]
    if phase == "delivery":
        if targets is not None:
            raise ValueError("交付片段须使用 dialog.delivery_segments 明确选择。")
        return _delivery(state, m)
    a = state["artifacts"]
    keys = m._targets(state, internal, targets)
    result = []

    def refs(sources):
        if _store is not None:
            for src in sources:
                _store.check_source(src)
        return [src["resource_id"] for src in sources]

    def bindings(sources):
        return [{k: src.get(k) for k in ("resource_id", "revision", "content_sha256")} for src in sources]

    if phase == "videos":
        workflow.validate_groups(state)
        blocked = workflow._blocked_videos(a)
        for group in a["video_groups"]["groups"]:
            # Production validates the entire sequence, even for a single target.
            segment, rev, sources = m._video_job(state, group)
            sid = segment.segment_id
            if sid not in keys:
                continue
            p = segment.video_request
            result.append(
                dict(
                    phase=phase,
                    key=sid,
                    model=p.model,
                    provider=m.DIRECT,
                    prompt=segment.prompt,
                    refs=refs(sources),
                    ref_bindings=bindings(sources),
                    revision=rev,
                    ratio=p.ratio,
                    duration=p.duration,
                    resolution=p.resolution,
                    audio=p.audio,
                    censoring_level=p.censoring_level,
                    blocked=sid in blocked,
                )
            )
        return result

    if phase == "assets":
        keys.sort(key=lambda k: bool(m._variant_base(a, k)))
    pending = set()
    for key in keys:
        base = m._variant_base(a, key) if phase == "assets" else None
        if base and base in pending:
            # Don't invent the future image, its hash or a revision for a dependent variant.
            result.append(
                dict(
                    phase=phase,
                    key=key,
                    deferred=True,
                    depends_on=base,
                    refs=[base],
                    prompt="",
                    model="",
                    revision="",
                )
            )
            continue
        job, rev, details = m._image_job(state, internal, key)
        versions = (a.get("image_versions") or {}).get(job.resource_id) or {}
        previous = versions.get(rev) or (a.get(m.IMAGE_KEYS[internal]) or {}).get(key) or {}
        reused = previous.get("revision") == rev
        if not reused:
            pending.add(key)
        result.append(
            dict(
                phase=phase,
                key=key,
                resource_id=job.resource_id,
                revision=rev,
                model=job.image_model,
                ratio=job.aspect_ratio,
                prompt=job.prompt,
                refs=refs(details["source_revisions"]),
                **({"ref_bindings": bindings(details["source_revisions"])} if phase == "frames" else {}),
                reused=reused,
                adopted=bool(job.reference_source),
            )
        )
    return result


def _charge(path, kind, cap):
    """Serialize all groups and processes before the HTTP send, including retries."""
    if type(cap) is not int or cap <= 0 or kind not in ("image", "video"):
        raise ValueError("没有可用的媒体提交授权。")
    with closing(sqlite3.connect(path, timeout=15)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS sends(kind TEXT, time TEXT DEFAULT CURRENT_TIMESTAMP)")
        used = db.execute("SELECT COUNT(*) FROM sends WHERE kind=?", (kind,)).fetchone()[0]
        if used >= cap:
            raise ValueError(f"{kind} 提交上限 {cap} 已达，未发送新请求。")
        db.execute("INSERT INTO sends(kind) VALUES(?)", (kind,))


def _hook(folder, kind, cap):
    async def before(request):
        if request.method == "POST":
            await asyncio.to_thread(_charge, folder / "media.sqlite3", kind, cap)
        elif request.method != "GET":
            raise ValueError("不允许未识别的媒体提交方式。")

    return before


def _store(settings, task_id, files):
    from chain_parallelism.infrastructure.s3 import S3ArtifactStore
    from chain_parallelism.ownership import owner_prefix

    class LabStore(S3ArtifactStore):
        """Keep the original revision inputs, but only ever sign bytes in the lab namespace."""

        def __init__(self):
            super().__init__(
                bucket=settings.s3_bucket,
                region=settings.s3_region,
                endpoint_url=settings.s3_endpoint_url,
                prefix=owner_prefix(settings.s3_prefix, "studio-lab:" + task_id),
            )
            self.lab_id = task_id
            self.verified_videos = {}
            self.local = {}
            self.aliases = {}
            self.staged = set()

        # When the request has legacy uploads, the production upload validator must
        # see their original task ID. All new journals and pixels still belong to the lab.
        def video_job_key(self, task_id, segment_id):
            return super().video_job_key(self.lab_id, segment_id)

        def media_key(self, task_id, name, **kw):
            return super().media_key(self.lab_id, name, **kw)

        def check_source(self, source):
            uri, sha = source["s3_url"], source["content_sha256"]
            if not uri.startswith("s3://") or not re.fullmatch("[0-9a-f]{64}", sha):
                raise ValueError("实跑只接受带摘要的 S3 图片归档，不自动请求外部图床。")
            try:
                super().reference_image_key(uri, task_id=self.lab_id)
                return
            except ValueError:
                pass
            if sha not in files:
                raise ValueError(f"{source['resource_id']} 缺少已验证的本地图片，请补充快照。")
            path = Path(files[sha])
            with path.open("rb") as f:
                head = f.read(12)
            ext = (
                "png"
                if head.startswith(b"\x89PNG\r\n\x1a\n")
                else "jpg"
                if head.startswith(b"\xff\xd8\xff")
                else "webp"
                if head[:4] == b"RIFF" and head[8:12] == b"WEBP"
                else None
            )
            if not ext:
                raise ValueError("实验参考图仅接受 PNG、JPEG 或 WebP。")
            key = self.upload_image_key(self.lab_id, "reference_" + sha[:32], ext)
            if self.aliases.setdefault(uri, key) != key:
                raise ValueError("同一参考图地址对应多个摘要。")
            self.local[key] = (path, sha, "image/" + ("jpeg" if ext == "jpg" else ext))

        def reference_image_key(self, uri, *, task_id):
            return self.aliases.get(uri) or super().reference_image_key(uri, task_id=self.lab_id)

        async def get_image(self, key):
            if key not in self.local:
                super().reference_image_key(self.object_url(key), task_id=self.lab_id)
                return await super().get_image(key)
            path, sha, mime = self.local[key]
            body = await asyncio.to_thread(path.read_bytes)
            if hashlib.sha256(body).hexdigest() != sha:
                raise ValueError("本地图片摘要与快照不符。")
            return body, mime

        async def reference_image_url(self, uri, *, task_id, expires_in=7200):
            key = self.reference_image_key(uri, task_id=task_id)
            if key in self.local and key not in self.staged:
                body, mime = await self.get_image(key)
                await self.put_bytes(key, body, mime)
                self.staged.add(key)
            return await super().reference_image_url(
                self.object_url(key), task_id=self.lab_id, expires_in=expires_in
            )

    return LabStore()


def _check_scope(state, ctx):
    tid = ctx.task_id
    if (
        not re.fullmatch(r"studio-lab-[a-zA-Z0-9_-]{1,180}", tid)
        or state["request"].get("task_id") != tid
        or getattr(ctx.reporter, "stage_recorder", None) is not None
    ):
        raise ValueError("须使用独立 studio-lab 任务编号和本地记录器。")
    p = state["request"]["production"]
    if p.get("review_workflow") != "episode_v2" or p.get("interaction_mode") != "review":
        raise ValueError("媒体实跑需要 episode_v2 审阅模式。")


@asynccontextmanager
async def bind(
    runtime, settings, run_dir, image_cap=0, video_cap=0, *, state, files, delivery=False, budget_dir=None
):
    """Bind production worker dependencies to a local reporter, never a shared task runtime."""
    import httpx
    from chain_parallelism import production as prod
    from chain_parallelism.subtitles.policy import asr_subtitles_enabled

    ctx = runtime.context
    _check_scope(state, ctx)
    if settings.s3_bucket.endswith(".invalid"):
        raise ValueError("真实媒体提交需要配置 S3_BUCKET")
    if video_cap and not settings.video_host:
        raise ValueError("真实视频提交需要配置 VIDEO_HOST")
    if type(delivery) is not bool or any(type(n) is not int or n < 0 for n in (image_cap, video_cap)):
        raise ValueError("提交上限必须是非负整数，交付授权必须是布尔值。")
    if not (image_cap or video_cap or delivery):
        raise ValueError("未授权任何媒体阶段，请改用离线计划。")
    folder = Path(budget_dir or run_dir)
    folder.mkdir(parents=True, exist_ok=True)
    p = state["request"]["production"]
    opts = prod.ProductionOptions.model_validate(p)
    async with AsyncExitStack() as stack:
        store = _store(settings, ctx.task_id, files)
        stack.callback(store.close)
        stack.callback(setattr, ctx.reporter, "store", getattr(ctx.reporter, "store", None))
        ctx.reporter.store = store
        for name in ("media_worker", "video_worker", "video_concat", "asr_service", "srt_worker"):
            stack.callback(setattr, ctx, name, getattr(ctx, name, None))
            setattr(ctx, name, None)
        # Make upstream frozen images available to text workers while this scope is open.
        # Mapping names is local only. Signing/staging happens on first use.
        for ref in state["request"].get("reference_images") or []:
            if not ref["s3_uri"].startswith("s3://"):
                raise ValueError("请使用已授权的 S3 原图归档，实验不直接读取外部图床。")
            if ref["content_hash"] in files:
                store.check_source(
                    dict(
                        resource_id=ref["reference_id"],
                        s3_url=ref["s3_uri"],
                        content_sha256=ref["content_hash"],
                    )
                )
        for field in ("layout_images", "variant_images", "first_frames"):
            for row in (state["artifacts"].get(field) or {}).values():
                image = row["image"]
                if not image["s3_url"].startswith("s3://"):
                    raise ValueError("实验不直接读取外部图床，请使用已授权的媒体归档。")
                if image.get("content_sha256") in files:
                    store.check_source(image)
        if image_cap or video_cap:
            if video_cap:
                from chain_parallelism.api_services.video_callbacks import (
                    VideoCallbackInbox,
                )

                VideoCallbackInbox(
                    None, base_url=settings.video_callback_base_url, video_host=settings.video_host
                ).check_config()

            async def client(kind, cap):
                hooks = {"request": [_hook(folder, kind, cap)]}
                return await stack.enter_async_context(httpx.AsyncClient(event_hooks=hooks))

            services = prod.build_media_services(
                prod.resolve_media_settings(settings),
                store=store,
                include_video=bool(video_cap),
                async_http_client=await client("image", image_cap),
                async_video_http_client=await client("video", video_cap) if video_cap else None,
            )
            stack.push_async_callback(services.aclose)
            if image_cap:
                ctx.media_worker = prod.MediaWorkerDeps(
                    services.image, asyncio.Semaphore(opts.image_concurrency)
                )
            if video_cap:
                v = opts.video_generation
                ctx.video_worker = prod.VideoWorkerDeps(
                    services.video, v, asyncio.Semaphore(v.concurrency), video_host=settings.video_host
                )
        if delivery:
            if not settings.concat_lambda_arn:
                raise ValueError("交付需要项目的 CONCAT_LAMBDA_ARN 配置。")
            from burn_receipt import build_client

            ctx.video_concat = prod.build_concat_context(
                ctx.task_id, settings=settings, store=store, client=build_client(settings, store, run_dir)
            )
            if asr_subtitles_enabled(p):
                from chain_parallelism.api_services.asr import build_asr_service

                ctx.asr_service = build_asr_service(settings)
                stack.push_async_callback(ctx.asr_service.aclose)
                if p.get("subtitle_review") == "llm":
                    params = {"srt_worker": prod.srt_worker_params(opts, settings)}
                    models = prod.build_step_models(params, settings=settings)
                    ctx.srt_worker = prod._srt_worker_deps(models, params, ctx.reporter)
        yield runtime


def _uploads(state, runtime):
    """Only the original upload ownership validator needs the historical ID."""
    from chain_parallelism.reference_images import (
        ReferenceImage,
        validate_task_references,
    )

    refs = [ReferenceImage.model_validate(r) for r in state["request"].get("reference_images") or []]
    if not refs:
        return runtime
    source = urlsplit(refs[0].s3_uri).path.rpartition("/uploads/")[-1].split("/")[0]
    validate_task_references(refs, source)
    context = copy(runtime.context)
    context.task_id = source
    return SimpleNamespace(context=context)


def _own_video(store, uri):
    # No resuming another task's callback or concatenating its source videos.
    root = store.object_url(store.prefix + "/media/")
    path = uri.removeprefix(root)
    return path != uri and re.fullmatch(
        r"\d{4}-\d{2}-\d{2}/" + re.escape(store.lab_id) + r"/[A-Za-z0-9_.-]+\.mp4", path
    )


async def render(state, runtime, writer, config):
    """Request one authorized stage via the same production boundary as the graph."""
    from chain_parallelism.creative.dialog_media import require_production_approval
    from chain_parallelism.creative.production import render_chapter

    ctx = runtime.context
    _check_scope(state, ctx)
    store = ctx.reporter.store
    dialog = state["dialog"]
    phase = dialog["phase"]
    deps = dict(
        layout=ctx.media_worker,
        assets=ctx.media_worker,
        frames=ctx.media_worker,
        videos=ctx.video_worker,
        delivery=ctx.video_concat,
    )
    if not deps.get(phase) or getattr(store, "lab_id", None) != ctx.task_id:
        raise ValueError(f"{phase} 缺少对应阶段的独立授权。")
    require_production_approval(state)
    jobs = plan(state, phase, None if phase == "delivery" else dialog.get("targets"), _store=store)
    if phase in ("layout", "assets", "frames"):
        runtime = _uploads(state, runtime)
    else:
        rows = (state["artifacts"].get("render_manifest") or {}).get("segments") or {}
        for job in jobs:
            if phase == "delivery":
                if any(not _own_video(store, rows[sid]["result"]["s3_url"]) for sid in job["refs"]):
                    raise ValueError("仅可交付本实验归档的视频。")
                continue
            previous = rows.get(job["key"]) or {}
            if previous.get("input_digest") == job["revision"] and previous.get("result"):
                if not _own_video(store, previous["result"].get("s3_url") or ""):
                    # Only the isolated task's production journal can authorize polling an
                    # unfinished clip. Never claim another project's provider receipt.
                    from chain_parallelism.creative.production import _runtime

                    scoped = _runtime(runtime, job["revision"]).context.reporter.store
                    saved = await store.get_json(scoped.video_job_key(ctx.task_id, job["key"]))
                    if not saved or saved.get("request_digest") != previous["result"].get("request_digest"):
                        raise ValueError("无法接管历史视频回执。请使用生成前的快照或明确创建新版本。")
    return await render_chapter(state, runtime, writer, config)


async def extra_node(state, runtime, writer, config):
    """Run after merging render's delta. Return the graph's follow-up delta, if any."""
    from chain_parallelism.creative import dialog, episode_v2_workflow, frame_audit
    from chain_parallelism.subtitles.nodes import review_and_render

    if state["dialog"].get("media_failure"):
        return {}
    ctx = runtime.context
    _check_scope(state, ctx)
    output = {}
    if state["dialog"]["phase"] == "delivery":
        if not ctx.video_concat:
            raise ValueError("交付及字幕流程未获授权。")
        output = await review_and_render(state, runtime, writer, config)
        state = {**state, **output}
    route = dialog.after_production(state)
    if route == "episode_frame_audit":
        if (
            state["dialog"]["phase"] != "frames"
            or not ctx.media_worker
            or not ctx.stage_models.get("manager")
        ):
            raise ValueError("首帧审查需要图片额度和写词模型。")
        return await frame_audit.audit_node(state, runtime, writer, config)
    if route == "episode_finish":
        output.update(episode_v2_workflow.finish(state))
    return output
