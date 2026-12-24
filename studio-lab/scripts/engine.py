"""Thin local host. Import only after lab has pinned the production checkout."""

import asyncio
import json
import time
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace as NS

import media
from chain_parallelism.config import Settings as Settings
from chain_parallelism.creative import episode_v2_roles as roles
from chain_parallelism.creative import episode_v2_workflow as flow
from chain_parallelism.creative import manager
from chain_parallelism.creative.episode_layouts import layout_ids
from chain_parallelism.creative.episode_portraits import portrait_assets
from chain_parallelism.creative.episode_timing import rounded_schedule
from chain_parallelism.llm_gateway.factory import (
    build_step_models,
)
from chain_parallelism.llm_gateway.factory import (
    close_shared_async_client as close_shared_async_client,
)
from chain_parallelism.observability import StepHandle, StepRecord
from chain_parallelism.orchestration.review_contract import ReviewReply
from chain_parallelism.production import ProductionOptions, production_params
from chain_parallelism.skill_runtime.registry import snapshot_references
from chain_parallelism.web_search.client import WebSearchError
from chain_parallelism.workflow import contract_digest as contract_digest
from view import (
    INDEX,
    LABELS,
    PHASES,
    card,
    clean,
    digest,
    inputs,
    locations,
    msg,
    outputs,
    read,
    reference_sets,
    save,
    walk,
)


def snapshot():
    return snapshot_references("creative.manager", episode=True, layout_episode=True)


def inject(refs, overrides):
    refs = deepcopy(refs)
    for k, file in overrides.items():
        if k not in refs or refs[k]["kind"] != "skill":
            raise ValueError("非当前项目的 Skill ID " + k)
        v = read(file)
        if not v.strip():
            raise ValueError("Skill 为空")
        refs[k].update(content=v, version=digest(v), chars=len(v))
    return refs


def merge(s, d):
    if not d:
        return
    for k, v in d.items():
        if k == "artifacts":
            s["artifacts"].update(v)
        else:
            s[k] = v


def writer(*a, **kw):
    pass


class Stop(Exception):
    pass


class Preview(Exception):
    pass


class Never:
    streaming = False

    def __init__(self, rep):
        self.rep = rep

    def bind_tools(self, tools, **kw):
        self.rep.tool_names = [t.name for t in tools]
        return self

    async def ainvoke(self, *a, **kw):
        raise RuntimeError("预览禁止访问模型")


class Recorder:
    def __init__(self, tid, store, limit, preview):
        self.task_id = tid
        self.stage = "creative"
        self.call_recorder = self
        self.store = store
        self.calls = []
        self.limit = limit
        self.n = 0
        self.preview = preview
        self.tool_names = []
        self.stage_recorder = None
        self.attachments = []
        self._attempts = {}

    @asynccontextmanager
    async def step(self, name, *, stage=None, model=None, params=None):
        # Reuse the bundled handle contract without creating a RunReporter or any sinks.
        self._attempts[name] = self._attempts.get(name, 0) + 1
        record = StepRecord(
            task_id=self.task_id,
            stage=stage or self.stage,
            step=name,
            model=model,
            params=dict(params or {}),
            attempts=self._attempts[name],
        )
        yield StepHandle(record)

    async def put_artifact(self, *a, **kw):
        pass

    async def search(self, *a, **kw):
        raise WebSearchError("实验环境已关闭外部检索")

    async def invoke(self, invoke, *, request, params, step, **kw):
        if self.n >= self.limit:
            raise Stop("达到本组 LLM 调用上限")
        self.n += 1
        row = dict(
            title=f"{step} · {self.n}",
            model=params.get("model", ""),
            messages=[msg(m) for m in request["messages"]],
            input=None,
            output=None,
            reasoning=None,
            seconds=None,
            tools=[],
            reply="",
            error="",
        )
        self.calls.append(row)
        if self.attachments:
            row["messages"].append(
                dict(type="human", name="附图索引（根据项目绑定关系还原）", content=self.attachments)
            )
            self.attachments = []
        if self.preview:
            row["title"] = "预览 · 未调用模型"
            row["tools"] = self.tool_names
            raise Preview
        start = time.perf_counter()
        try:
            answer = await invoke()
            u = getattr(answer, "usage_metadata", None) or {}
            row.update(
                input=u.get("input_tokens"),
                output=u.get("output_tokens"),
                reasoning=(u.get("output_token_details") or {}).get("reasoning"),
                reply=msg(answer),
            )
            return answer
        except Exception as e:
            row["error"] = type(e).__name__
            raise
        finally:
            row["seconds"] = round(time.perf_counter() - start, 3)


KEEP = (
    ("portrait_evidence", "portrait_evidence_versions"),
    ("story_spec", "story_emotion_curve"),
    ("director_estimate", "layout_specs", "layout_images", "approved_layouts"),
    ("director_draft", "director_storyboard", "director_layout_revisions"),
    ("asset_specs", "asset_variants", "selected_variant_ids", "variant_images"),
    (
        "video_groups",
        "prompt_pairs",
        "first_frames",
        "approved_frames",
        "rejected_video_prompts",
        "frame_review_issues",
        "frame_review_index",
    ),
)


def validate_upstream(s, i):
    a = s["artifacts"]

    def check(phase):
        flow._validate_submission({**s, "dialog": {"phase": phase}}, max_clips=flow.MAX_CLIPS)

    if i > 1:
        check("story")
    if i > 2:
        check("estimate")
        lids = layout_ids(a)
        if lids:
            check("layout")
            for k in lids:
                if (
                    not (rev := (a.get("approved_layouts") or {}).get(k))
                    or rev != a["layout_images"][k]["revision"]
                ):
                    raise ValueError("缺少经确认的当前版平面图 " + k)
            for key in ("layout_specs", "layout_images"):
                a[key] = {k: a[key][k] for k in lids}
    if i > 3:
        check("director")
        if not a.get("director_storyboard") or a["director_storyboard"] != a["director_draft"]:
            raise ValueError("分镜尚未确认，或当前草稿与确认稿不符")
    if i > 4:
        check("assets")
        missing = set(flow._target_ids(s, "assets")) - set(a.get("variant_images") or {})
        if missing:
            raise ValueError("缺少资产 " + ",".join(sorted(missing)))
        flow._completed_images(s, "assets")
    if i > 5:
        check("photography")
        if not a.get("approved_frames") or a["approved_frames"] != flow._completed_images(s, "frames"):
            raise ValueError("需要完整且已批准的对应版本首帧")
        flow.validate_groups(s)


def initial(src, i, refs, tid):
    req = deepcopy(src["request"])
    req.update(task_id=tid, project_id=tid, run_id="run_" + tid)
    req.pop("execution_fingerprint", None)
    art = manager.empty_artifacts()
    for j in range(i):
        art.update({k: deepcopy(src["artifacts"][k]) for k in KEEP[j] if k in src["artifacts"]})
        if j == 0 and i > 1 and req.get("reference_images"):
            art.update(portrait_assets(req, art))
    s = dict(
        request=req,
        records=deepcopy(src["records"]),
        artifacts=art,
        observations=[],
        creative_references=refs,
        creative_seen_layouts={},
        creative_photography_candidates={},
    )
    if not roles.enabled(s):
        raise ValueError("仅支持单集 episode_v2 审阅流程")
    # Only rendering consumes old timings. Keep the approved pair's pinned timing rule.
    if i == 6 and src.get("creative_references"):
        s["creative_references"] = deepcopy(src["creative_references"])
    validate_upstream(s, i)
    if i > 1:
        prior = [r for r in src.get("dialog", {}).get("history", []) if INDEX.get(r.get("stage"), 9) < i]
        d = dict(
            turn=i - 1 + (i > 2 and bool(layout_ids(art))),
            round=max((r.get("round", 0) for r in prior), default=0),
            history=prior,
        )
        s["dialog"] = flow._author(s, d, PHASES[i]) if i < 6 else flow._produce(s, d, "videos")
    return s


def revise_video(original, src, refs, changed):
    """Run manual video edits through the same production tool and optimistic lock."""
    state = initial(original, 6, refs, "studio-lab-" + uuid.uuid4().hex)
    state["dialog"] = flow._author(state, state["dialog"], "photography", revise=True)
    tools = manager.build_tools(state, web_search=NS(search=writer))
    tool = next(t for t in tools if t.name == "revise_segment_prompt")
    for field in changed:
        sid = field.split(".")[2]
        old = state["artifacts"]["prompt_pairs"][sid]
        prompt = src["artifacts"]["prompt_pairs"][sid]["video_prompt"]
        receipt = json.loads(
            tool.invoke(dict(segment_id=sid, expected_version=old["version"], video_prompt=prompt))
        )
        if receipt.get("status") != "saved" or receipt.get("failed"):
            raise ValueError("视频词校验失败 " + sid + " " + str(receipt.get("failed")))
        validated = state["artifacts"]["prompt_pairs"][sid]
        # A new photography save can drop the review_parent_revision of a repaired
        # frame. Stage 6 is a fixed-frame experiment. Keep its approved image lineage
        # and apply only the validated motion text. _video_job rechecks every revision.
        if any(
            validated.get(k) != old.get(k)
            for k in (
                "image_prompt",
                "reference_ids",
                "layout_revision",
                "reference_revisions",
                "video_references",
                "direction_digest",
                "shot_end_seconds",
            )
        ):
            raise ValueError("校验后绑定信息发生变化，不能复用当前首帧 " + sid)
        src["artifacts"]["prompt_pairs"][sid]["video_prompt"] = validated["video_prompt"]


async def director_context(src, s, runtime, stage, changed):
    """Only restore a completed estimate and layout. Rebuild system and stage messages."""
    ctx = src.get("creative_role_contexts", {}).get("director") or {}
    history = (
        ctx.get("creative_messages")
        or (src.get("creative_messages") if src.get("creative_role") == "director" else [])
        or []
    )

    def command(x):
        if x.get("type") == "human" and str(x.get("content", "")).startswith("Chapter review turn:\n"):
            return json.loads(x["content"].split("\n", 1)[1])
        return {}

    stop = next((j for j, x in enumerate(history) if command(x).get("stage") == "director"), len(history))
    before = history[:stop]
    if (
        changed
        or len(before) < 4
        or command(before[2]).get("stage") != "estimate"
        or any(x.get("name") == "save_director_scene" for x in before)
        or before[-1]["type"] != "tool"
    ):
        stage["raw"]["导演上下文"] = "根据已确认上游重新组装，未沿用历史对话"
        return
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    msgs = []
    for x in before[3:]:
        if x["type"] == "ai":
            msgs.append(AIMessage(content=x.get("content", ""), tool_calls=x.get("tool_calls", [])))
        elif x["type"] == "tool":
            msgs.append(ToolMessage(content=x["content"], name=x.get("name"), tool_call_id=x["tool_call_id"]))
        elif x["type"] == "human":
            msgs.append(HumanMessage(content=x["content"]))
        else:
            return
    d = s["dialog"]
    s["dialog"] = flow._author(s, dict(turn=command(before[2])["turn"] - 1, round=0, history=[]), "estimate")
    merge(s, await manager.prepare(s, runtime, writer, {}))
    s["creative_messages"][3:] = msgs
    s["creative_dialog_turn"] = d["turn"] - 1
    s["dialog"] = d
    for x in before:
        if x["type"] == "tool" and x.get("name") in manager.RETRIEVAL_TOOLS:
            item = json.loads(x["content"])
            if item.get("status") == "ok":
                s["creative_loaded"].append(item["reference_id"])
    stage["raw"]["导演上下文"] = "当前系统与 Skill + 快照中本次导演分镜前的估时和平面图对话"


def restore_usage(s, src, i):
    if i == 1:
        return
    histories = src.get("creative_role_contexts") or {}
    names = ["writer"] + (["director"] if i >= 4 else [])
    previous = [x for role in names for x in (histories.get(role) or {}).get("creative_messages", [])]
    if i == 3:
        previous += [msg(x) for x in s.get("creative_messages", [])]
    reads = [
        json.loads(x["content"])
        for x in previous
        if x.get("type") == "tool" and x.get("name") in manager.BUDGETED_RETRIEVAL_TOOLS
    ]
    s.update(
        creative_turns=sum(x["type"] == "ai" for x in previous),
        creative_retrieval_calls=len(reads),
        creative_retrieved_chars=sum(x.get("chars") or 0 for x in reads),
    )


def approve(s):
    p = flow.review_payload(s, s["request"]["task_id"])
    if p.get("retry") or "approve" not in p["actions"] or p.get("reply_only"):
        raise Stop("流程需要人工处理，未自动重试或跳过审阅 " + str(s["dialog"].get("message", "")))
    merge(s, flow.apply_reply(s, p, ReviewReply(action="approve", revision=p["revision"])))


def ref_info(s, stage):
    r = s["creative_references"]
    role = s.get("creative_role")
    if role:
        ids = roles.role_skill_ids(role, r)
        stage["raw"]["已注入 Skill"] = {k: r[k]["version"] for k in ids}
        stage["raw"]["角色"] = role
    stage["raw"]["时长规则"] = "四舍五入" if rounded_schedule(s) else "旧版"
    stage["raw"]["模型参数"] = s["request"]["production"].get("manager")


async def author(s, runtime, stage):
    merge(s, await manager.prepare(s, runtime, writer, {}))
    ref_info(s, stage)
    if s["dialog"]["phase"] == "director":
        stage["raw"]["实际随请求附加的平面图"] = list(roles.layouts_for_direction(s))
    if s["dialog"]["phase"] == "assets":
        stage["raw"]["资产关联场景"] = roles.asset_plan_scenes(s)
    step = "creative_think"
    while step == "creative_think":
        # The production recorder intentionally omits image blocks from audit_messages.
        # Supply identifiers and hashes in the lab report, never signed URLs.
        ids = roles.layouts_for_direction(s) or list(roles.asset_plan_scenes(s))
        runtime.context.reporter.attachments = [
            dict(
                layout_id=k,
                revision=s["artifacts"]["approved_layouts"][k],
                sha256=s["artifacts"]["layout_images"][k]["image"]["content_sha256"],
            )
            for k in ids
        ]
        merge(s, await manager.think(s, runtime, writer, {}))
        step = manager.after_think(s)
        if step == "creative_tools":
            n = len(s["creative_messages"])
            merge(s, await manager.execute(s, runtime, writer, {}))
            rows = [msg(x) for x in s["creative_messages"][n:]]
            if stage["calls"]:
                stage["calls"][-1]["tools"] = rows
            step = manager.after_tools(s)
    if step != "episode_handoff":
        raise Stop(
            f"流程暂停于 {step} "
            + str(
                s.get("last_issues")
                or s.get("creative_question")
                or s.get("dialog", {}).get("message")
                or "请人工确认"
            )
        )
    merge(s, flow.handoff(s))


async def brief(text, settings):
    from chain_parallelism.lab_entry import (
        ProjectInput,
        producer_template,
        production_input,
    )
    from chain_parallelism.orchestration.invocation import prepare_invocation
    from chain_parallelism.workflow import execution_fingerprint

    key = digest(text)[:20]
    raw = production_input(
        {"source": text},
        {"settings": ProjectInput(title="Studio Lab").model_dump_json(), "id": "p-" + key},
        "studio-lab-" + key,
        enable_web_search=False,
    )
    req = producer_template(raw).with_manager_budget(settings.producer_max_tokens)
    req = req.model_copy(update={"execution_fingerprint": execution_fingerprint(req, settings)})

    async def empty(*args):
        return NS(values={})

    _, s = await prepare_invocation(NS(aget_state=empty), req, "studio-lab-" + key)
    return s


def build_runtime(s, settings, files, args):
    tid = s["request"]["task_id"]
    p = s["request"]["production"]
    opts = ProductionOptions.model_validate(p)
    params = production_params(opts, settings)
    rep = Recorder(tid, files, args.max_calls, args.mode == "plan")
    models = (
        {"manager": Never(rep)}
        if rep.preview or args.start == 6
        else build_step_models(params, settings=settings)
    )
    ctx = NS(
        task_id=tid,
        project_id=tid,
        run_id="run_" + tid,
        stage="creative",
        stage_params=params,
        stage_models=models,
        reporter=rep,
        records=s["records"],
        report_profile=s["request"].get("report_profile"),
        production=opts,
        output_language=s["request"].get("output_language", "zh-Hans"),
        media_worker=None,
        video_worker=None,
        video_concat=None,
        asr_service=None,
        srt_worker=None,
        web_search=rep if p.get("enable_web_search") else None,
    )
    return NS(context=ctx)


def snapshot_state(s, trial, files, source):
    from langchain_core.messages import BaseMessage

    def plain(v):
        if isinstance(v, BaseMessage):
            return {
                k: plain(getattr(v, k))
                for k in ("type", "name", "tool_call_id", "content", "tool_calls")
                if hasattr(v, k)
            }
        if isinstance(v, dict):
            return {
                k: plain(x)
                for k, x in v.items()
                if k not in ("additional_kwargs", "response_metadata", "reasoning_content")
            }
        if isinstance(v, (tuple, list)):
            return [plain(x) for x in v]
        return v

    import shutil

    root = trial / "snapshot"
    root.mkdir(exist_ok=True)
    save(root / "state.json", plain(s))
    save(
        root / "manifest.json",
        dict(source=source, phase=s.get("dialog", {}).get("phase"), schema="studio-lab-snapshot-v1"),
    )
    index = {}
    for r in walk([s["request"], s["artifacts"]]):
        for uri in locations(r):
            if uri not in files.by_uri or uri in index:
                continue
            src = files.by_uri[uri]
            rel = "media/" + digest(uri)[:24] + src.suffix
            (root / "media").mkdir(exist_ok=True)
            if not (root / rel).exists():
                shutil.copyfile(src, root / rel)
            index[uri] = rel
    save(root / "files.json", index)


async def cache_media(s, files, store, trial):
    from urllib.parse import urlsplit

    for r in walk(s["artifacts"]):
        for uri in locations(r):
            if uri in files.by_uri or not uri.startswith(store.object_url(store.prefix + "/media/")):
                continue
            key = urlsplit(uri).path.lstrip("/")
            if "/" + store.lab_id + "/" not in "/" + key:
                continue
            if verified := getattr(store, "verified_videos", {}).get(uri):
                path, sha = verified
                files.add(uri, path, sha)
                continue
            dest = trial / (digest(uri)[:24] + (".mp4" if key.endswith(".mp4") else ".img"))
            if key.endswith(".mp4"):
                await asyncio.to_thread(store.client().download_file, store.bucket, key, str(dest))
            elif key.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
                body, _ = await store.get_image(store.reference_image_key(uri, task_id=store.lab_id))
                dest.write_bytes(body)
            else:
                continue
            files.add(uri, dest, r.get("content_sha256"))


def plan_jobs(stage, jobs):
    stage["raw"].setdefault("媒体请求", []).extend(jobs)
    for j in jobs:
        info = " · ".join(
            str(v)
            for v in [j.get("model"), j.get("ratio"), str(j["duration"]) + "s" if j.get("duration") else None]
            if v
        )
        stage["inputs"].insert(0, card("提交 · " + j["key"], j.get("prompt") or info, "job:" + j["key"], j))


async def simulate(src, refs, settings, args, stage, files, changed):
    i = stage["id"]
    tid = "studio-lab-" + uuid.uuid4().hex
    s = initial(src, i, refs, tid)
    rt = build_runtime(s, settings, files, args)
    rep = rt.context.reporter
    rep.calls = stage["calls"]
    if i == 3:
        await director_context(src, s, rt, stage, changed)
    restore_usage(s, src, i)
    ref_info(s, stage)
    if i < 6:
        try:
            await author(s, rt, stage)
        except Preview:
            pass
    else:
        plan_jobs(stage, media.plan(s, "videos"))
        stage["ref_sets"] = reference_sets(s, i, files, jobs=stage["raw"]["媒体请求"], unsent=True)
    if i < 6:
        stage["raw"]["合并后写词参数"] = rt.context.stage_params["manager"].model_dump()
    stage.update(
        status="planned", note="已组装首轮请求，未调用模型" if i != 6 else "已按生产代码组装视频请求，未提交"
    )
    if i == 2:
        stage["note"] = "预览从导演估时开始。平面图写词依赖估时结果"
    if stage["calls"]:
        stage["outputs"] = [
            card(
                "待发送的首轮上下文",
                f"共 {len(stage['calls'][0]['messages'])} 条消息，详见待发请求",
                detail=stage["calls"][0]["messages"],
            )
        ]
    else:
        stage["outputs"] = [
            card("待提交 · " + j["key"], j["prompt"], detail=j) for j in stage["raw"].get("媒体请求", [])
        ]
    if i in (2, 4, 5) and not changed:
        # Show the old job arguments separately. Do not inject these in prepare/think.
        try:
            stage["raw"]["历史媒体参数对照（非新产物）"] = media.plan(
                src, {2: "layout", 4: "assets", 5: "frames"}[i]
            )
        except (ValueError, KeyError, TypeError):
            pass


async def run(src, refs, settings, args, stages, trial, files, changed, source):
    tid = "studio-lab-" + uuid.uuid4().hex
    i = args.start
    st = stages[i - 1]
    s = initial(src, i, refs, tid)
    rt = build_runtime(s, settings, files, args)
    rep = rt.context.reporter
    if i == 3:
        await director_context(src, s, rt, st, changed)
    restore_usage(s, src, i)
    async with AsyncExitStack() as stack:
        if args.images or args.videos:
            await stack.enter_async_context(
                media.bind(
                    rt,
                    settings,
                    trial,
                    args.images,
                    args.videos,
                    state=s,
                    files=files.by_sha,
                    budget_dir=args.out / "budget",
                    delivery=args.delivery,
                )
            )
        while True:
            st = stages[i - 1]
            st.update(inputs=inputs(s, i, files), status="partial")
            rep.calls = st["calls"]
            start = time.perf_counter()
            try:
                ref_info(s, st)
                if i < 6:
                    st["raw"]["合并后写词参数"] = rt.context.stage_params["manager"].model_dump()
                while True:
                    d = s.get("dialog") or {}
                    mode = d.get("mode", "create")
                    phase = d.get("phase", "story")
                    if INDEX.get(phase) != i:
                        raise Stop("流程要求返回 " + phase + "，已暂停")
                    if mode in ("create", "revise"):
                        await author(s, rt, st)
                    elif mode == "produce":
                        jobs = media.plan(s, phase, d.get("targets"))
                        plan_jobs(st, jobs)
                        if phase in ("layout", "assets", "frames") and not args.images:
                            if i == args.end:
                                st.update(status="ok", note="写词通过项目校验，按要求停在出图前")
                                return
                            raise Stop("写词通过，下一阶段需要新图。未授权出图，未使用历史图代替")
                        if phase == "videos" and not args.videos:
                            raise Stop("已组装视频参数，未授权提交")
                        if phase == "delivery" and not args.delivery:
                            raise Stop("未授权交付")
                        merge(s, await media.render(s, rt, writer, {}))
                        if s.get("dialog", {}).get("media_failure") or s.get("last_status") == "partial":
                            await cache_media(s, files, rep.store, trial)
                            raise Stop("媒体未全部成功，保留已完成内容 " + str(s.get("last_issues") or ""))
                        merge(s, await media.extra_node(s, rt, writer, {}))
                        await cache_media(s, files, rep.store, trial)
                        if s.get("dialog", {}).get("media_failure") or s.get("last_status") in (
                            "blocked",
                            "partial",
                            "failed",
                        ):
                            error = (s["artifacts"].get("subtitles") or {}).get("error")
                            raise Stop("审核或字幕交付尚未完成 " + str(error or s.get("last_issues") or ""))
                        if phase == "delivery" and s["artifacts"].get("video_concat"):
                            note = "已生成交付文件"
                            if s["artifacts"]["video_concat"].get("duration_source") == "ffprobe":
                                note += "，字幕成片时长由本机核验"
                            st.update(status="ok", note=note)
                            return
                    elif mode == "review":
                        if phase == "videos" and not args.delivery:
                            st.update(status="ok", note="分段视频已完成，未申请交付")
                            return
                        if phase == "delivery":
                            raise Stop("交付等待人工确认")
                        approve(s)
                    else:
                        raise Stop("需要人工处理 " + str(d.get("message") or mode))
                    if s.get("last_status") == "completed":
                        st.update(status="ok", note="已到达生产流程终点")
                        return
                    dest = INDEX[s["dialog"]["phase"]]
                    if dest > i:
                        st.update(
                            status="ok",
                            note="本地已通过审阅节点" if mode == "review" else "本阶段没有需生成的地点图",
                        )
                        break
                    if dest < i:
                        raise Stop("生产流程要求退回 " + LABELS[dest] + "，请查看审阅信息")
            except Stop as e:
                st.update(status="partial", note=str(e))
                return
            except Exception as e:
                st.update(status="error", note=describe(e))
                return
            finally:
                st.update(seconds=round(time.perf_counter() - start, 3), outputs=outputs(s, i, files))
                if i in (5, 6):
                    st["ref_sets"] = reference_sets(
                        s, i, files, jobs=st["raw"].get("媒体请求", []),
                        unsent=not (args.images if i == 5 else args.videos),
                    )
                st["raw"]["最后状态"] = s.get("last_status")
                st["raw"]["校验信息"] = s.get("last_issues")
                snapshot_state(s, trial, files, source)
            if i == args.end:
                return
            i = dest
            if i > args.end:
                return


def describe(e):
    return (
        type(e).__name__
        + " "
        + (
            clean(str(e))[:360]
            if isinstance(e, (KeyError, ValueError, TypeError, AttributeError, Stop))
            else "请检查本地依赖、额度、连接与账号权限"
        )
    )
